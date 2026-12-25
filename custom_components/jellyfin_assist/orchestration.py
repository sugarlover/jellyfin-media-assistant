"""Native media resolution and orchestration formerly implemented as YAML scripts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import random
import re
import time
from typing import Any

from .const import (
    ATTR_CONFIG_ENTRY_ID,
    DOMAIN,
    GENRE_SONG_COUNT,
    QUEUE_PLAYER_OPERATIONS,
    SERVICE_GET_ALBUM_TRACKS,
    SERVICE_GET_ARTIST_TRACKS,
    SERVICE_GET_PLAYLIST_TRACKS,
    SERVICE_QUEUE_ADD,
    SERVICE_QUEUE_CLEAR,
    SERVICE_RESOLVE_MEDIA_PLAYER,
    SERVICE_RESUME_MEDIA_REQUEST,
    SERVICE_SEARCH,
    SERVICE_SEARCH_EPISODE,
    SERVICE_SEARCH_SEASON,
    SERVICE_SEARCH_SERIES,
)
from .item_lookup import async_get_native_item
from .media_actions import (
    async_play_item,
    async_prepare_play_session,
    async_queue_add_item,
    async_queue_insert_next_item,
)
from .queue_control import async_queue_command
from .runtime import JellyfinAssistRuntime
from .series_selection import select_generic_series_episodes

_PLAYABLE_ITEM_TYPES = frozenset({"Movie", "Episode", "Audio", "MusicVideo", "Video"})
_CONTAINER_ITEM_TYPES = frozenset({"series", "musicalbum", "musicartist", "musicplaylist", "playlist"})
_WHITESPACE_RE = re.compile(r"\s+")
_NORMALIZE_KEY_RE = re.compile(r"[^a-z0-9]+")

_LOGGER = logging.getLogger(__name__)


class _StageTimer:
    """Wall-clock checkpoint logger for orchestrator path stages (JMA_PERF)."""

    def __init__(self) -> None:
        self._start = time.perf_counter()

    def log(self, stage: str) -> None:
        elapsed_ms = round((time.perf_counter() - self._start) * 1000, 1)
        _LOGGER.debug("JMA_PERF: stage=%s ms=%.1f", stage, elapsed_ms)


def _text(value: Any) -> str:
    return "" if value in (None, "") else str(value).strip()


def _optional_int(value: Any) -> int | None:
    if value in (None, "", "None", "none"):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _runtime_action_data(runtime: JellyfinAssistRuntime, data: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(data)
    if runtime.entry_id:
        result.setdefault(ATTR_CONFIG_ENTRY_ID, runtime.entry_id)
    return result


async def _action(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    service: str,
    data: Mapping[str, Any],
    *,
    context: Any = None,
) -> dict[str, Any]:
    """Call one native Jellyfin Assist action and normalize its response."""

    response = await hass.services.async_call(
        DOMAIN,
        service,
        _runtime_action_data(runtime, data),
        blocking=True,
        return_response=True,
        context=context,
    )
    return dict(response) if isinstance(response, Mapping) else {}


def _state_friendly_name(hass: Any, entity_id: str) -> str:
    state = hass.states.get(entity_id) if getattr(hass, "states", None) else None
    attrs = getattr(state, "attributes", {}) or {}
    return _text(attrs.get("friendly_name")) or entity_id


def _requested_entity_display_name(requested_player: str) -> str:
    requested = _text(requested_player)
    if not requested.startswith("media_player."):
        return ""
    return requested.split(".", 1)[1].replace("_", " ").title().replace(" Tv", " TV")


def _clean_message(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", value).strip()


def _base_result(
    *,
    success: bool,
    status: str,
    operation: str,
    intent: Any,
    query: Any,
    message: str,
    jellyfin_id: Any = None,
    item: Any = None,
    items: Sequence[Any] | None = None,
    playback_plan: Sequence[Any] | None = None,
    media_player: Any = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "success": success,
        "status": status,
        "operation": operation,
        "intent": intent,
        "query": query,
        "message": message,
        "speak": message,
        "display": message,
        "jellyfin_id": jellyfin_id,
        "item": item,
        "items": list(items or []),
        "playback_plan": list(playback_plan or []),
        "media_player": media_player,
        **extra,
    }


def _normalize_key(value: Any) -> str:
    text = _text(value).lower().replace("’", "'").replace("&", "and")
    return _NORMALIZE_KEY_RE.sub(" ", text).strip()


def _runtime_minutes(raw: Mapping[str, Any]) -> int | None:
    ticks = raw.get("RunTimeTicks")
    if ticks is None:
        return None
    try:
        return round(int(ticks or 0) / 600_000_000)
    except (TypeError, ValueError):
        return None


def normalize_jellyfin_item(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize one raw Jellyfin item using the historical script contract."""

    item_type = _text(raw.get("Type"))
    item_type_key = item_type.lower()
    artists = raw.get("Artists")
    artist_name = ""
    if isinstance(artists, Sequence) and not isinstance(artists, (str, bytes)) and artists:
        artist_name = _text(artists[0])
    user_data = raw.get("UserData") if isinstance(raw.get("UserData"), Mapping) else {}
    parent_index = raw.get("ParentIndexNumber")
    index = raw.get("IndexNumber")
    return {
        "id": raw.get("Id"),
        "name": raw.get("Name", "Unknown"),
        "type": item_type,
        "year": raw.get("ProductionYear"),
        "runtime_minutes": _runtime_minutes(raw),
        "genres": list(raw.get("Genres") or []),
        "rating": raw.get("CommunityRating"),
        "description": raw.get("Overview") or "",
        "series_name": raw.get("SeriesName") or "",
        "series_id": raw.get("SeriesId") or "",
        "season_name": f"Season {parent_index}" if item_type_key == "episode" and parent_index is not None else "",
        "season_number": parent_index if item_type_key == "episode" else None,
        "index_number": index,
        "episode_number": index if item_type_key == "episode" else None,
        "disc_number": parent_index if item_type_key == "audio" else None,
        "track_number": index if item_type_key == "audio" else None,
        "artist_name": artist_name,
        "album_artist": raw.get("AlbumArtist") or "",
        "album": raw.get("Album") or "",
        "is_played": bool(user_data.get("Played", False)),
        "is_favorite": bool(user_data.get("IsFavorite", False)),
        "official_rating": raw.get("OfficialRating"),
        "community_rating": raw.get("CommunityRating"),
    }


async def _search(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    query: str,
    media_type: str | None = None,
    artist: str = "",
    series: str = "",
    year: int | None = None,
    context: Any = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {"query": query}
    if media_type:
        data["media_type"] = media_type
    if artist:
        data["artist"] = artist
    if series:
        data["series"] = series
    if year is not None:
        data["year"] = year
    response = await _action(hass, runtime, SERVICE_SEARCH, data, context=context)
    return response if isinstance(response, Mapping) else {"items": []}


def _items(response: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = response.get("items", [])
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def _confirmation_item(response: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return one explicit confirmation candidate from a search response."""

    confirmation = response.get("confirmation")
    if not isinstance(confirmation, Mapping):
        return None
    item = confirmation.get("item")
    return dict(item) if isinstance(item, Mapping) else None


def _raw_items(response: Mapping[str, Any]) -> list[dict[str, Any]]:
    content = response.get("content")
    raw = content.get("Items", []) if isinstance(content, Mapping) else []
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def _series_episode_item(raw: Mapping[str, Any], *, series_name: str, series_id: str, default_season: int) -> dict[str, Any]:
    season = raw.get("ParentIndexNumber")
    episode = raw.get("IndexNumber")
    return {
        "id": raw.get("Id"),
        "name": raw.get("Name", ""),
        "type": "Episode",
        "year": raw.get("ProductionYear"),
        "series_name": series_name,
        "series_id": series_id,
        "season": int(season) if season is not None else default_season,
        "episode": int(episode or 0),
        "runtime_minutes": _runtime_minutes(raw) or 0,
        "official_rating": raw.get("OfficialRating", ""),
    }


def _album_track_item(raw: Mapping[str, Any], *, album_name: str, album_artist_name: str) -> dict[str, Any]:
    artists = raw.get("Artists")
    track_artist = album_artist_name
    if isinstance(artists, Sequence) and not isinstance(artists, (str, bytes)) and artists:
        track_artist = _text(artists[0]) or album_artist_name
    disc = int(raw.get("ParentIndexNumber") or 1)
    track = int(raw.get("IndexNumber") or 0)
    return {
        "id": raw.get("Id"),
        "name": raw.get("Name", ""),
        "type": "Audio",
        "year": raw.get("ProductionYear"),
        "runtime_minutes": _runtime_minutes(raw) or 0,
        "artist_name": track_artist,
        "album_artist": raw.get("AlbumArtist") or album_artist_name,
        "album": raw.get("Album") or album_name,
        "parent_index_number": disc,
        "index_number": track,
        "disc_number": disc,
        "track_number": track,
    }


class AlbumLookupError(LookupError):
    """Structured marker for a failed album track lookup (HTTP error).

    Subclass of ``LookupError`` so existing ``except LookupError`` callers
    continue to work, while callers that need to distinguish a transport
    failure (``album_lookup_failed``) from an empty catalog (``album_empty``)
    can catch :class:`AlbumLookupError` specifically instead of substring-
    matching the message text.
    """


async def _build_album_track_plan(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    album_id: str,
    album_name: str,
    album_artist_name: str,
    context: Any = None,
) -> list[dict[str, Any]]:
    """Fetch one album's tracks by ID and build the ``_album_track_item`` plan.

    Shared by the resolver's search-backed musicalbum arm and its by-ID
    entry point so both paths build an identical, ordered track plan (the
    catalog response is already sorted by ``ParentIndexNumber,IndexNumber``).
    Raises :class:`AlbumLookupError` when the transport lookup fails, and
    plain ``LookupError`` when the album is resolvable but has no playable
    tracks. Callers preserve the ``album_lookup_failed`` vs ``album_empty``
    distinction by catching :class:`AlbumLookupError` specifically.
    """
    response = await _action(
        hass,
        runtime,
        SERVICE_GET_ALBUM_TRACKS,
        {"album_id": album_id},
        context=context,
    )
    status = int(response.get("status", 0) or 0)
    album_items = _raw_items(response)
    if status != 200:
        raise AlbumLookupError(
            f"Album track lookup for {album_id} failed with status {status}"
        )
    if not album_items:
        raise LookupError(f"Album {album_id} has no playable tracks")
    return [
        _album_track_item(raw, album_name=album_name, album_artist_name=album_artist_name)
        for raw in album_items
    ]


def _artist_track_item(raw: Mapping[str, Any], *, artist_name: str) -> dict[str, Any]:
    artists = raw.get("Artists")
    track_artist = artist_name
    if isinstance(artists, Sequence) and not isinstance(artists, (str, bytes)) and artists:
        track_artist = _text(artists[0]) or artist_name
    disc = int(raw.get("ParentIndexNumber") or 1)
    track = int(raw.get("IndexNumber") or 0)
    return {
        "id": raw.get("Id"),
        "name": raw.get("Name", ""),
        "type": "Audio",
        "year": raw.get("ProductionYear"),
        "runtime_minutes": _runtime_minutes(raw) or 0,
        "artist_name": track_artist,
        "album_artist": raw.get("AlbumArtist") or "",
        "album": raw.get("Album") or "",
        "parent_index_number": disc,
        "index_number": track,
        "disc_number": disc,
        "track_number": track,
    }


def _playlist_track_item(raw: Mapping[str, Any], *, playlist_name: str) -> dict[str, Any]:
    """Build a replayable playlist queue item from a ``get_playlist_tracks`` row.

    Verbatim mirror of :func:`_album_track_item` (Q5); the only difference is
    that a playlist track does not self-reference its container, so the
    playlist identity is carried on the runtime (``queued_playlist_id``)
    rather than on the item itself.
    """

    artists = raw.get("Artists")
    track_artist = _text(artists[0]) if isinstance(artists, Sequence) and not isinstance(artists, (str, bytes)) and artists else ""
    disc = int(raw.get("ParentIndexNumber") or 1)
    track = int(raw.get("IndexNumber") or 0)
    return {
        "id": raw.get("Id"),
        "name": raw.get("Name", ""),
        "type": "Audio",
        "year": raw.get("ProductionYear"),
        "runtime_minutes": _runtime_minutes(raw) or 0,
        "artist_name": track_artist,
        "album_artist": raw.get("AlbumArtist") or "",
        "album": raw.get("Album") or "",
        "playlist_name": playlist_name,
        "parent_index_number": disc,
        "index_number": track,
        "disc_number": disc,
        "track_number": track,
    }


async def async_resolve_playlist_id(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    query: str,
    context: Any = None,
) -> dict[str, Any]:
    """Resolve a spoken playlist name to a single Jellyfin ``playlist_id``.

    Dedicated path for card-4 voice phrasings.  Uses a direct
    ``GetItems`` query with ``IncludeItemTypes=MusicPlaylist`` at the
    user-scoped root — deliberately bypassing the catalog index so
    ``SUPPORTED_CATALOG_MEDIA_TYPES`` and unqualified "play X"
    resolution are left byte-for-byte unchanged (Q3).

    Returns a ``_base_result``-shaped mapping.  ``success`` is True
    only when exactly one playlist matches; ``jellyfin_id`` carries
    the resolved playlist id.
    """

    normalized_query = _text(query)
    if not normalized_query:
        return _base_result(
            success=False,
            status="not_found",
            operation="resolve",
            intent="MusicPlaylist",
            query=query,
            message='I need a playlist name to resolve.',
            media_type="MusicPlaylist",
        )

    try:
        response = await runtime.client.async_get_items(
            runtime.user_id,
            include_item_types="MusicPlaylist",
            search_term=normalized_query,
            recursive=True,
        )
    except Exception:
        return _base_result(
            success=False,
            status="api_error",
            operation="resolve",
            intent="MusicPlaylist",
            query=normalized_query,
            message="I could not search Jellyfin for that playlist.",
            media_type="MusicPlaylist",
        )

    items = [
        dict(item)
        for item in response.get("Items", [])
        if isinstance(item, Mapping) and _text(item.get("Type")) == "Playlist"
    ]
    if not items:
        return _base_result(
            success=False,
            status="not_found",
            operation="resolve",
            intent="MusicPlaylist",
            query=normalized_query,
            message=f'I could not find the playlist "{normalized_query}".',
            media_type="MusicPlaylist",
        )
    if len(items) > 1:
        names = ", ".join(_text(item.get("Name")) or "?" for item in items[:5])
        return _base_result(
            success=False,
            status="multiple_matches",
            operation="resolve",
            intent="MusicPlaylist",
            query=normalized_query,
            message=f'I found {len(items)} playlists matching "{normalized_query}" ({names}). Please use a more specific name.',
            items=[
                {
                    "id": _text(item.get("Id")),
                    "name": _text(item.get("Name")) or "?",
                    "type": "MusicPlaylist",
                }
                for item in items
            ],
            media_type="MusicPlaylist",
        )

    selected = items[0]
    playlist_id = _text(selected.get("Id"))
    playlist_name = _text(selected.get("Name")) or normalized_query
    return _base_result(
        success=True,
        status="resolved",
        operation="resolve",
        intent="MusicPlaylist",
        query=normalized_query,
        message=f"Found playlist: {playlist_name}.",
        jellyfin_id=playlist_id,
        item={"id": playlist_id, "name": playlist_name, "type": "MusicPlaylist"},
        items=[{"id": playlist_id, "name": playlist_name, "type": "MusicPlaylist"}],
        media_type="MusicPlaylist",
    )


async def async_resolve_tv_episode(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    series_id: str,
    series_name: str,
    season: int,
    episode: int,
    context: Any = None,
) -> dict[str, Any]:
    """Resolve a numbered episode with the historical resolver contract."""

    response = await _action(
        hass,
        runtime,
        SERVICE_SEARCH_EPISODE,
        {"series_id": series_id, "season": season, "episode": episode},
        context=context,
    )
    status = int(response.get("status", 0) or 0)
    raw = _raw_items(response)
    success = status == 200 and len(raw) == 1
    if status != 200:
        resolver_status = "api_error"
        message = f"The Jellyfin episode search failed with HTTP status {status}."
    elif not raw:
        resolver_status = "not_found"
        message = f"No episode was found for {series_name}, season {season}, episode {episode}."
    elif len(raw) > 1:
        resolver_status = "multiple_matches"
        message = f"Jellyfin returned multiple episodes for {series_name}, season {season}, episode {episode}."
    else:
        resolver_status = "resolved"
        message = f"Found {raw[0].get('Name', '')} — {series_name}, season {season}, episode {episode}."
    return {
        "success": success,
        "status": resolver_status,
        "http_status": status,
        "jellyfin_id": raw[0].get("Id") if len(raw) == 1 else None,
        "episode_name": raw[0].get("Name", "") if len(raw) == 1 else "",
        "series_id": series_id,
        "series_name": series_name,
        "season": season,
        "episode": episode,
        "message": message,
    }


async def async_resolve_episode_title(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    episode_title: str,
    series_name: str,
    media_player: str = "",
    context: Any = None,
) -> dict[str, Any]:
    """Resolve an episode title inside one exact parent series."""

    series_search = await _search(
        hass,
        runtime,
        query=series_name,
        media_type="Series",
        context=context,
    )
    candidates = _items(series_search)
    key = _normalize_key(series_name)
    exact = [item for item in candidates if _normalize_key(item.get("name")) == key]
    series_items = exact or candidates
    if not series_items:
        message = f'I could not find the TV series "{series_name}" needed to find "{episode_title}".'
        return _base_result(
            success=False,
            status="series_not_found",
            operation="resolve",
            intent="Episode",
            query=episode_title,
            message=message,
            media_player=media_player,
            media_type="Episode",
        )
    if len(series_items) > 1:
        message = f'I found more than one TV series matching "{series_name}". Please use a more specific series title.'
        return _base_result(
            success=False,
            status="series_ambiguous",
            operation="resolve",
            intent="Episode",
            query=episode_title,
            message=message,
            media_player=media_player,
            items=series_items,
            media_type="Episode",
        )

    series_item = series_items[0]
    series_id = _text(series_item.get("id"))
    resolved_series_name = _text(series_item.get("name")) or series_name
    response = await _action(
        hass,
        runtime,
        "search_episode_title",
        {"series_id": series_id, "episode_title": episode_title},
        context=context,
    )
    status = int(response.get("status", 0) or 0)
    raw_candidates = _raw_items(response)
    title_key = _normalize_key(episode_title)
    exact_episodes = [item for item in raw_candidates if _normalize_key(item.get("Name")) == title_key]
    raw_episodes = exact_episodes or raw_candidates
    if status != 200:
        message = f'Jellyfin could not search {resolved_series_name} for "{episode_title}".'
        return _base_result(
            success=False,
            status="episode_lookup_failed",
            operation="resolve",
            intent="Episode",
            query=episode_title,
            message=message,
            media_player=media_player,
            media_type="Episode",
            http_status=status,
        )

    normalized = []
    for raw in raw_episodes:
        season = raw.get("ParentIndexNumber")
        episode = raw.get("IndexNumber")
        normalized.append(
            {
                "id": raw.get("Id"),
                "name": raw.get("Name", ""),
                "type": "Episode",
                "year": raw.get("ProductionYear"),
                "runtime_minutes": _runtime_minutes(raw) or 0,
                "genres": list(raw.get("Genres") or []),
                "rating": raw.get("CommunityRating"),
                "description": raw.get("Overview") or "",
                "series_name": resolved_series_name,
                "series_id": series_id,
                "season_name": f"Season {season}" if season is not None else "",
                "season_number": season,
                "episode_number": episode,
                "parent_index_number": season,
                "index_number": episode,
                "official_rating": raw.get("OfficialRating") or "",
            }
        )
    if not normalized:
        message = f'I could not find anything matching "{episode_title}" from {resolved_series_name}.'
        return _base_result(
            success=False,
            status="not_found",
            operation="resolve",
            intent="Episode",
            query=episode_title,
            message=message,
            media_player=media_player,
            media_type="Episode",
        )
    if len(normalized) > 1:
        message = f'I found {len(normalized)} episodes named "{episode_title}" in {resolved_series_name}. Please select one.'
        return _base_result(
            success=False,
            status="multiple_matches",
            operation="resolve",
            intent="Episode",
            query=episode_title,
            message=message,
            media_player=media_player,
            items=normalized,
            media_type="Episode",
        )

    selected = normalized[0]
    description = _text(selected.get("name")) or episode_title
    description += f" from {resolved_series_name}"
    if selected.get("season_number") is not None:
        description += f", Season {selected['season_number']}"
    if selected.get("episode_number") is not None:
        description += f", Episode {selected['episode_number']}"
    message = _clean_message(f"Found {description}.")
    return _base_result(
        success=True,
        status="resolved",
        operation="resolve",
        intent="Episode",
        query=episode_title,
        message=message,
        jellyfin_id=selected.get("id"),
        item=selected,
        items=normalized,
        playback_plan=[selected],
        media_player=media_player,
        media_type="Episode",
    )


async def async_resolve_media_intent(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    query: str,
    media_type: str | None = None,
    artist: str = "",
    year: int | None = None,
    series: str = "",
    season: int | None = None,
    episode: int | None = None,
    album_id: str | None = None,
    reset_album_tracking: bool = True,
    context: Any = None,
) -> dict[str, Any]:
    """Resolve one media request into the established playback-plan contract.

    An explicit ``album_id`` short-circuits the catalog search: the album's
    tracks are fetched directly by ID (``SERVICE_GET_ALBUM_TRACKS``) and the
    playback-plan contract is built from the caller-supplied ``query`` /
    ``artist`` / ``year`` item fields. This is the canonical by-ID path
    used by pending-container selections, and is type-agnostic by design
    so future container types (series, musicartist, musicplaylist) can
    reuse the same mechanism in a separate change.
    """

    explicit_album_id = _text(album_id)
    if explicit_album_id:
        selected = {
            "id": explicit_album_id,
            "name": _text(query),
            "type": "MusicAlbum",
            "album_artist": _text(artist),
            "year": _optional_int(year),
        }
        selected_name = _text(selected.get("name")) or _text(query)
        album_artist = _text(selected.get("album_artist"))
        try:
            plan = await _build_album_track_plan(
                hass,
                runtime,
                album_id=explicit_album_id,
                album_name=selected_name,
                album_artist_name=album_artist,
                context=context,
            )
        except AlbumLookupError as exc:
            message = (
                f"I found {selected_name}, but I could not retrieve its tracks from Jellyfin."
            )
            return _base_result(
                success=False,
                status="album_lookup_failed",
                operation="resolve",
                intent="MusicAlbum",
                query=_text(selected_name),
                message=message,
                jellyfin_id=explicit_album_id,
                item=selected,
                items=[selected],
                media_type="MusicAlbum",
            )
        except LookupError as exc:
            message = (
                f"I found {selected_name}, but it has no playable tracks in Jellyfin."
            )
            return _base_result(
                success=False,
                status="album_empty",
                operation="resolve",
                intent="MusicAlbum",
                query=_text(selected_name),
                message=message,
                jellyfin_id=explicit_album_id,
                item=selected,
                items=[selected],
                media_type="MusicAlbum",
            )
        # Reset album tracking only AFTER the plan is validated (F1): a failed
        # or empty lookup must not wipe completion progress. Matches the
        # search-arm ordering in the musicalbum arm below.
        album_store = runtime.album_tracking_store
        if reset_album_tracking and album_store is not None and runtime.user_id:
            try:
                await album_store.reset_album(runtime.user_id, explicit_album_id)
            except Exception:
                _LOGGER.debug(
                    "Album tracking: reset_album failed for %s; continuing",
                    explicit_album_id,
                    exc_info=True,
                )
        suffix = f" by {album_artist}" if album_artist else ""
        plural = "s" if len(plan) != 1 else ""
        message = f"Found {selected_name}{suffix}. The album contains {len(plan)} track{plural}."
        return _base_result(
            success=True,
            status="resolved",
            operation="resolve",
            intent="MusicAlbum",
            query=_text(selected_name),
            message=message,
            jellyfin_id=explicit_album_id,
            item=selected,
            items=[selected],
            playback_plan=plan,
            media_type="MusicAlbum",
        )

    requested_type = _text(media_type) or None
    requested_artist = _text(artist)
    requested_year = _optional_int(year)
    requested_series = _text(series)
    # Season 0 is intentionally not a valid numbered-season input on the orchestrator path;
    # it falls through to generic series resolution, which starts at Season 1 or the earliest available season.
    requested_season = _optional_int(season)
    requested_episode = _optional_int(episode)

    if requested_season is not None and requested_episode is not None:
        series_search = await _search(
            hass,
            runtime,
            query=query,
            media_type="Series",
            context=context,
        )
        series_items = _items(series_search)
        if not series_items:
            message = (
                f'I could not find the TV series "{query}" needed to resolve '
                f"Season {requested_season}, Episode {requested_episode}."
            )
            return _base_result(
                success=False,
                status="series_not_found",
                operation="resolve",
                intent="Episode",
                query=query,
                message=message,
                media_type="Series",
                season=requested_season,
                episode=requested_episode,
            )
        if len(series_items) > 1:
            message = f'I found {len(series_items)} TV series matching "{query}". Please select one.'
            return _base_result(
                success=False,
                status="multiple_series_matches",
                operation="resolve",
                intent="Episode",
                query=query,
                message=message,
                items=series_items,
                media_type="Series",
                season=requested_season,
                episode=requested_episode,
            )
        selected_series = series_items[0]
        series_id = _text(selected_series.get("id"))
        resolved_series_name = _text(selected_series.get("name")) or query
        episode_resolution = await async_resolve_tv_episode(
            hass,
            runtime,
            series_id=series_id,
            series_name=resolved_series_name,
            season=requested_season,
            episode=requested_episode,
            context=context,
        )
        episode_item = {
            "id": episode_resolution.get("jellyfin_id"),
            "name": episode_resolution.get("episode_name", ""),
            "type": "Episode",
            "series_name": resolved_series_name,
            "series_id": series_id,
            "season": requested_season,
            "episode": requested_episode,
        }
        found = bool(episode_resolution.get("jellyfin_id"))
        message = _text(episode_resolution.get("message")) or "Unable to resolve the requested episode."
        return _base_result(
            success=bool(episode_resolution.get("success", False)),
            status=_text(episode_resolution.get("status")) or "unknown",
            operation="resolve",
            intent="Episode",
            query=query,
            message=message,
            jellyfin_id=episode_resolution.get("jellyfin_id"),
            item=episode_item if found else None,
            items=[episode_item] if found else [],
            playback_plan=[episode_item] if found else [],
            media_type="Episode",
            season=requested_season,
            episode=requested_episode,
        )

    primary = await _search(
        hass,
        runtime,
        query=query,
        media_type=requested_type,
        artist=requested_artist,
        series=requested_series,
        year=requested_year,
        context=context,
    )
    primary_items = _items(primary)
    primary_confirmation = _confirmation_item(primary)
    episode_items: list[dict[str, Any]] = []
    audio_items: list[dict[str, Any]] = []
    episode_confirmation: dict[str, Any] | None = None
    audio_confirmation: dict[str, Any] | None = None
    if requested_type is None and not primary_items and primary_confirmation is None:
        episode_search = await _search(
            hass,
            runtime,
            query=query,
            media_type="Episode",
            artist=requested_artist,
            series=requested_series,
            year=requested_year,
            context=context,
        )
        episode_items = _items(episode_search)
        episode_confirmation = _confirmation_item(episode_search)
        if not episode_items and episode_confirmation is None:
            audio_search = await _search(
                hass,
                runtime,
                query=query,
                media_type="Audio",
                artist=requested_artist,
                series=requested_series,
                year=requested_year,
                context=context,
            )
            audio_items = _items(audio_search)
            audio_confirmation = _confirmation_item(audio_search)

    search_items = episode_items or audio_items or primary_items
    confirmation_item = (
        episode_confirmation or audio_confirmation or primary_confirmation
    )
    fallback_media_type: str | None = requested_type
    if fallback_media_type is None and episode_items:
        fallback_media_type = "Episode"
    elif fallback_media_type is None and audio_items:
        fallback_media_type = "Audio"
    elif fallback_media_type is None and episode_confirmation is not None:
        fallback_media_type = "Episode"
    elif fallback_media_type is None and audio_confirmation is not None:
        fallback_media_type = "Audio"

    if not search_items and confirmation_item is not None:
        description = _pending_direct_description(confirmation_item)
        message = (
            f"I found a possible match: {description}. "
            "Please confirm before playback."
        )
        confirmation_media_type = (
            fallback_media_type or _text(confirmation_item.get("type")) or None
        )
        return _base_result(
            success=False,
            status="confirmation_required",
            operation="resolve",
            intent=confirmation_media_type,
            query=query,
            message=message,
            confirmation=confirmation_item,
            media_type=confirmation_media_type,
        )

    if not search_items:
        message = f'I could not find anything matching "{query}"'
        if requested_artist:
            message += f" by {requested_artist}"
        if requested_series:
            message += f" from {requested_series}"
        message += "."
        return _base_result(
            success=False,
            status="not_found",
            operation="resolve",
            intent=fallback_media_type,
            query=query,
            message=message,
            media_type=requested_type,
        )

    if len(search_items) > 1:
        message = f'I found {len(search_items)} possible matches for "{query}". Please select one.'
        return _base_result(
            success=False,
            status="multiple_matches",
            operation="resolve",
            intent=fallback_media_type,
            query=query,
            message=message,
            items=search_items,
            media_type=fallback_media_type,
        )

    selected = search_items[0]
    selected_type = _text(selected.get("type"))
    selected_type_key = selected_type.lower()
    selected_id = _text(selected.get("id"))
    selected_name = _text(selected.get("name")) or query

    if selected_type_key == "series":
        if requested_season is None and requested_episode is None:
            response = await _action(
                hass,
                runtime,
                SERVICE_SEARCH_SERIES,
                {"series_id": selected_id},
                context=context,
            )
            status = int(response.get("status", 0) or 0)
            if status != 200:
                message = f"I found {selected_name}, but I could not retrieve its episode list from Jellyfin."
                return _base_result(
                    success=False,
                    status="series_lookup_failed",
                    operation="resolve",
                    intent="Series",
                    query=query,
                    message=message,
                    jellyfin_id=selected_id,
                    item=selected,
                    items=search_items,
                    media_type="Series",
                )
            series_items = _raw_items(response)
            selected_rows = select_generic_series_episodes(series_items)
            if not selected_rows:
                message = f"I found {selected_name}, but no playable episodes are available in Jellyfin."
                return _base_result(
                    success=False,
                    status="series_empty",
                    operation="resolve",
                    intent="Series",
                    query=query,
                    message=message,
                    jellyfin_id=selected_id,
                    item=selected,
                    items=search_items,
                    media_type="Series",
                )
            plan = [
                _series_episode_item(
                    raw,
                    series_name=selected_name,
                    series_id=selected_id,
                    default_season=1,
                )
                for raw in selected_rows
            ]
            start_season = int(plan[0]["season"])
            plan_seasons = {int(item["season"]) for item in plan}
            if len(plan_seasons) == 1:
                message = f"Found {selected_name}. Season {start_season} contains {len(plan)} episodes."
            else:
                last_season = max(plan_seasons)
                message = (
                    f"Found {selected_name}. I selected {len(plan)} episodes "
                    f"spanning Season {start_season} through Season {last_season}."
                )
            return _base_result(
                success=True,
                status="resolved",
                operation="resolve",
                intent="Series",
                query=query,
                message=message,
                jellyfin_id=selected_id,
                item=selected,
                items=search_items,
                playback_plan=plan,
                media_type="Series",
                season=start_season,
            )

        resolved_season = requested_season or 1
        response = await _action(
            hass,
            runtime,
            SERVICE_SEARCH_SEASON,
            {"series_id": selected_id, "season": resolved_season},
            context=context,
        )
        status = int(response.get("status", 0) or 0)
        season_items = _raw_items(response)
        if status != 200:
            message = f"I found {selected_name}, but I could not retrieve Season {resolved_season} from Jellyfin."
            return _base_result(
                success=False,
                status="season_lookup_failed",
                operation="resolve",
                intent="Series",
                query=query,
                message=message,
                jellyfin_id=selected_id,
                item=selected,
                items=search_items,
                media_type="Series",
                season=resolved_season,
            )
        if not season_items:
            message = f"I found {selected_name}, but Season {resolved_season} has no episodes in Jellyfin."
            return _base_result(
                success=False,
                status="season_not_found",
                operation="resolve",
                intent="Series",
                query=query,
                message=message,
                jellyfin_id=selected_id,
                item=selected,
                items=search_items,
                media_type="Series",
                season=resolved_season,
            )
        plan = [
            _series_episode_item(
                raw,
                series_name=selected_name,
                series_id=selected_id,
                default_season=resolved_season,
            )
            for raw in season_items
        ]
        message = f"Found {selected_name}. Season {resolved_season} contains {len(season_items)} episodes."
        return _base_result(
            success=True,
            status="resolved",
            operation="resolve",
            intent="Series",
            query=query,
            message=message,
            jellyfin_id=selected_id,
            item=selected,
            items=search_items,
            playback_plan=plan,
            media_type="Series",
            season=resolved_season,
        )

    if selected_type_key == "musicalbum":
        album_artist = _text(selected.get("album_artist")) or _text(selected.get("artist_name"))
        try:
            plan = await _build_album_track_plan(
                hass,
                runtime,
                album_id=selected_id,
                album_name=selected_name,
                album_artist_name=album_artist,
                context=context,
            )
        except AlbumLookupError as exc:
            message = (
                f"I found {selected_name}, but I could not retrieve its tracks from Jellyfin."
            )
            return _base_result(
                success=False,
                status="album_lookup_failed",
                operation="resolve",
                intent="MusicAlbum",
                query=query,
                message=message,
                jellyfin_id=selected_id,
                item=selected,
                items=search_items,
                media_type="MusicAlbum",
            )
        except LookupError as exc:
            message = (
                f"I found {selected_name}, but it has no playable tracks in Jellyfin."
            )
            return _base_result(
                success=False,
                status="album_empty",
                operation="resolve",
                intent="MusicAlbum",
                query=query,
                message=message,
                jellyfin_id=selected_id,
                item=selected,
                items=search_items,
                media_type="MusicAlbum",
            )
        # Reset album tracking before building the full-track queue (D3).
        # Skipped when a resume request resolved the album: resuming must
        # preserve the completed tracks, not clear them.
        album_store = runtime.album_tracking_store
        if reset_album_tracking and album_store is not None and runtime.user_id:
            try:
                await album_store.reset_album(runtime.user_id, selected_id)
            except Exception:
                _LOGGER.debug(
                    "Album tracking: reset_album failed for %s; continuing",
                    selected_id,
                    exc_info=True,
                )
        suffix = f" by {album_artist}" if album_artist else ""
        plural = "s" if len(plan) != 1 else ""
        message = f"Found {selected_name}{suffix}. The album contains {len(plan)} track{plural}."
        return _base_result(
            success=True,
            status="resolved",
            operation="resolve",
            intent="MusicAlbum",
            query=query,
            message=message,
            jellyfin_id=selected_id,
            item=selected,
            items=search_items,
            playback_plan=plan,
            media_type="MusicAlbum",
        )

    if selected_type_key == "musicartist":
        physical_ids = selected.get("physical_ids")
        if not isinstance(physical_ids, list) or not physical_ids:
            physical_ids = [selected_id]
        response = await _action(
            hass,
            runtime,
            SERVICE_GET_ARTIST_TRACKS,
            {"artist_id": ",".join(_text(value) for value in physical_ids if _text(value))},
            context=context,
        )
        status = int(response.get("status", 0) or 0)
        artist_items = _raw_items(response)
        artist_name = _text(selected.get("name")) or selected_name
        if status != 200:
            message = f"I found {artist_name}, but I could not retrieve the artist's tracks from Jellyfin."
            return _base_result(
                success=False,
                status="artist_lookup_failed",
                operation="resolve",
                intent="MusicArtist",
                query=query,
                message=message,
                jellyfin_id=selected_id,
                item=selected,
                items=search_items,
                media_type="MusicArtist",
            )
        if not artist_items:
            message = f"I found {artist_name}, but Jellyfin has no playable tracks for that artist."
            return _base_result(
                success=False,
                status="artist_empty",
                operation="resolve",
                intent="MusicArtist",
                query=query,
                message=message,
                jellyfin_id=selected_id,
                item=selected,
                items=search_items,
                media_type="MusicArtist",
            )
        artist_items.sort(
            key=lambda raw: (
                int(raw.get("ProductionYear") or 9999),
                _text(raw.get("Album")).lower(),
                int(raw.get("ParentIndexNumber") or 1),
                int(raw.get("IndexNumber") or 0),
                _text(raw.get("Name")).lower(),
            )
        )
        plan = [_artist_track_item(raw, artist_name=artist_name) for raw in artist_items]
        message = f"Found {artist_name}. The artist has {len(artist_items)} playable tracks."
        return _base_result(
            success=True,
            status="resolved",
            operation="resolve",
            intent="MusicArtist",
            query=query,
            message=message,
            jellyfin_id=selected_id,
            item=selected,
            items=search_items,
            playback_plan=plan,
            media_type="MusicArtist",
        )

    year_text = f" ({selected.get('year')})" if selected.get("year") else ""
    message = f"I found {selected_name}{year_text} as a {selected_type}."
    result = _base_result(
        success=True,
        status="resolved",
        operation="resolve",
        intent=selected_type,
        query=query,
        message=message,
        jellyfin_id=selected_id,
        item=selected,
        items=search_items,
        playback_plan=[selected],
        media_type=selected_type,
    )
    result["display"] = f"I found {selected_name}{year_text} — {selected_type}."
    return result


async def _normalize_playback_plan(
    runtime: JellyfinAssistRuntime,
    playback_plan: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for value in playback_plan:
        item = dict(value)
        if _text(item.get("type")) != "Episode":
            normalized.append(item)
            continue
        existing_series = _text(item.get("series_name")) or _text(item.get("series"))
        existing_season = (
            item.get("season_number")
            if item.get("season_number") is not None
            else item.get("parent_index_number")
            if item.get("parent_index_number") is not None
            else item.get("season")
        )
        existing_episode = (
            item.get("episode_number")
            if item.get("episode_number") is not None
            else item.get("index_number")
            if item.get("index_number") is not None
            else item.get("episode")
        )
        raw: dict[str, Any] = {}
        if not existing_series or existing_season in (None, "") or existing_episode in (None, ""):
            try:
                raw = await async_get_native_item(runtime, _text(item.get("id")))
            except Exception:
                raw = {}
        normalized.append(
            {
                "id": item.get("id"),
                "name": item.get("name", "Unknown"),
                "type": "Episode",
                "year": item.get("year") if item.get("year") is not None else raw.get("ProductionYear"),
                "runtime_minutes": item.get("runtime_minutes"),
                "genres": list(item.get("genres") or []),
                "rating": item.get("rating") if item.get("rating") is not None else raw.get("CommunityRating"),
                "description": item.get("description") or raw.get("Overview") or "",
                "series_name": existing_series or raw.get("SeriesName") or "",
                "series_id": item.get("series_id") or raw.get("SeriesId") or "",
                "season": existing_season if existing_season not in (None, "") else raw.get("ParentIndexNumber", ""),
                "episode": existing_episode if existing_episode not in (None, "") else raw.get("IndexNumber", ""),
                "official_rating": item.get("official_rating") or raw.get("OfficialRating") or "",
            }
        )
    return normalized


def _pending_choice_text(items: Sequence[Mapping[str, Any]]) -> str:
    choices: list[str] = []
    for index, item in enumerate(items, start=1):
        choice = f"{index}. {_text(item.get('name')) or 'Unknown'}"
        item_type = _text(item.get("type")).lower()
        artist = _text(item.get("artist_name")) or _text(item.get("album_artist"))
        if item_type == "audio" and artist:
            choice += f" by {artist}"
        if item.get("year"):
            choice += f" ({item.get('year')})"
        choices.append(choice)
    return "\n".join(choices)


def _play_description(resolver: Mapping[str, Any], first_item: Mapping[str, Any], query: str) -> str:
    intent = _text(resolver.get("intent"))
    if intent == "Series":
        resolver_item = resolver.get("item") if isinstance(resolver.get("item"), Mapping) else {}
        series_name = _text(resolver_item.get("name")) or _text(first_item.get("series_name")) or query
        season = resolver.get("season") or first_item.get("season") or 1
        return f"{series_name}, Season {season}"
    if intent == "Episode":
        description = _text(first_item.get("name")) or "the requested episode"
        series_name = _text(first_item.get("series_name"))
        if series_name:
            description += f" from {series_name}"
        if first_item.get("season") is not None:
            description += f", Season {first_item.get('season')}"
        if first_item.get("episode") is not None:
            description += f", Episode {first_item.get('episode')}"
        return description
    if _text(first_item.get("type")) == "Audio":
        description = _text(first_item.get("name")) or "the requested audio"
        artist = _text(first_item.get("artist_name")) or _text(first_item.get("album_artist"))
        if artist:
            description += f" by {artist}"
        return description
    description = _text(first_item.get("name")) or "the requested media"
    if first_item.get("year"):
        description += f" ({first_item.get('year')})"
    return description


def _added_description(resolver: Mapping[str, Any], playback_plan: Sequence[Mapping[str, Any]], query: str) -> str:
    if len(playback_plan) == 1:
        item = playback_plan[0]
        description = _text(item.get("name")) or "the requested media"
        if item.get("year"):
            description += f" ({item.get('year')})"
        return description
    if _text(resolver.get("intent")) == "Series":
        resolver_item = resolver.get("item") if isinstance(resolver.get("item"), Mapping) else {}
        series_name = _text(resolver_item.get("name")) or _text(playback_plan[0].get("series_name")) or query
        season = resolver.get("season") or playback_plan[0].get("season") or 1
        return f"Season {season} of {series_name}"
    return f"{len(playback_plan)} items"


async def _async_execute_playback_plan(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    resolver: Mapping[str, Any],
    playback_plan: Sequence[Mapping[str, Any]],
    *,
    operation: str,
    media_player: str,
    media_player_name: str,
    context: Any = None,
    start_position_ticks: int | None = None,
) -> dict[str, Any]:
    """Execute a resolved playback plan: add, prepare, clear, queue, play.

    Shared tail for :func:`async_media_orchestrator` and the pending
    Musicalbum arm: both build a resolver-shaped mapping plus a normalized
    playback plan here and route the queue/prepare/clear/add/play sequence
    through the same code path (F4). ``operation`` selects the add-only
    path (no clear, no playback) or the play path (clear, per-item add,
    ``async_play_item`` on the first item).
    """
    query = resolver.get("query")
    timer = _StageTimer()

    if operation == "add":
        add_results: list[dict[str, Any]] = []
        for item in playback_plan:
            add_result = await async_queue_add_item(
                hass,
                runtime,
                item=item,
                media_player=media_player,
            )
            add_results.append(add_result)
            if not add_result.get("success", False):
                message = (
                    f"I found {_text(item.get('name')) or 'the requested media'}, but I could not add it "
                    f"to the queue for {media_player_name}."
                )
                return _base_result(
                    success=False,
                    status="queue_add_failed",
                    operation="add",
                    intent=resolver.get("intent"),
                    query=query,
                    message=message,
                    jellyfin_id=item.get("id"),
                    item=item,
                    items=resolver.get("items", []),
                    playback_plan=playback_plan,
                    media_player=media_player,
                    add_results=add_results,
                )
        description = _clean_message(_added_description(resolver, playback_plan, _text(query)))
        message = f"Added {description} to the queue for {media_player_name}."
        one_item = playback_plan[0] if len(playback_plan) == 1 else None
        timer.log("playback_strategy")
        timer.log("response_build")
        return _base_result(
            success=True,
            status="added",
            operation="add",
            intent=resolver.get("intent"),
            query=query,
            message=message,
            jellyfin_id=one_item.get("id") if one_item else None,
            item=one_item,
            items=resolver.get("items", []),
            playback_plan=playback_plan,
            media_player=media_player,
            media_player_name=media_player_name,
            add_results=add_results,
        )

    if operation == "insert_next":
        insert_results: list[dict[str, Any]] = []
        for item in playback_plan:
            insert_result = await async_queue_insert_next_item(
                hass,
                runtime,
                item=item,
                media_player=media_player,
            )
            insert_results.append(insert_result)
            if not insert_result.get("success", False):
                message = (
                    f"I found {_text(item.get('name')) or 'the requested media'}, but I could not insert it "
                    f"next in the queue for {media_player_name}."
                )
                return _base_result(
                    success=False,
                    status="queue_insert_failed",
                    operation="insert_next",
                    intent=resolver.get("intent"),
                    query=query,
                    message=message,
                    jellyfin_id=item.get("id"),
                    item=item,
                    items=resolver.get("items", []),
                    playback_plan=playback_plan,
                    media_player=media_player,
                    insert_results=insert_results,
                )
        one_item = playback_plan[0] if len(playback_plan) == 1 else None
        timer.log("playback_strategy")
        timer.log("response_build")
        return _base_result(
            success=True,
            status="inserted",
            operation="insert_next",
            intent=resolver.get("intent"),
            query=query,
            message=f"Inserted {_text(one_item.get('name')) or 'the requested media'} next in the queue for {media_player_name}.",
            jellyfin_id=one_item.get("id") if one_item else None,
            item=one_item,
            items=resolver.get("items", []),
            playback_plan=playback_plan,
            media_player=media_player,
            media_player_name=media_player_name,
            insert_results=insert_results,
        )

    if operation == "play":
        # Stage 3 (BR1/B2): a fresh play rebuild replaces the active queue,
        # so a prior restart-cycle forcing marker no longer applies -- but
        # only for the player that owns the cycle. Unrelated playback on
        # another player must never clear or leak it. Add/insert_next
        # deliberately keep the marker (the cycle continues).
        if _owns_restart_cycle(runtime, media_player):
            runtime.restart_cycle_episode_ids = frozenset()
            runtime.restart_cycle_media_player = None
        # The queue for this player is rebuilt, so any persisted cycle entry
        # for (user, player) ends here -- the consumer reads it per-player.
        if runtime.series_tracking_store is not None and runtime.user_id:
            await _async_clear_restart_cycle_persisted(runtime, media_player)

    session = await async_prepare_play_session(hass, runtime, media_player=media_player)
    if not session.get("success", False):
        message = f"I resolved the media request, but I could not reset the repeat settings for {media_player_name}."
        timer.log("response_build")
        return _base_result(
            success=False,
            status="repeat_reset_failed",
            operation="play",
            intent=resolver.get("intent"),
            query=query,
            message=message,
            jellyfin_id=resolver.get("jellyfin_id"),
            item=resolver.get("item"),
            items=resolver.get("items", []),
            playback_plan=playback_plan,
            media_player=media_player,
            repeat_reset_response=session,
        )

    clear_response = await _action(
        hass,
        runtime,
        SERVICE_QUEUE_CLEAR,
        {"media_player": media_player},
        context=context,
    )
    if int(clear_response.get("status", 0) or 0) != 200:
        message = "I resolved the media request, but I could not clear the media queue."
        timer.log("response_build")
        return _base_result(
            success=False,
            status="queue_clear_failed",
            operation="play",
            intent=resolver.get("intent"),
            query=query,
            message=message,
            jellyfin_id=resolver.get("jellyfin_id"),
            item=resolver.get("item"),
            items=resolver.get("items", []),
            playback_plan=playback_plan,
            media_player=media_player,
            queue_response=clear_response,
        )

    last_queue_response: dict[str, Any] = clear_response
    for item in playback_plan:
        item_type = _text(item.get("type"))
        queue_response = await _action(
            hass,
            runtime,
            SERVICE_QUEUE_ADD,
            {
                "media_player": media_player,
                "id": _text(item.get("id")),
                "name": _text(item.get("name")),
                "type": item_type,
                "artist": _text(item.get("artist_name")) or _text(item.get("album_artist")) or _text(item.get("artist")),
                "album": _text(item.get("album")),
                "series": _text(item.get("series_name")) or _text(item.get("series")),
                "season": "" if item_type == "Audio" else item.get("season_name") or item.get("season") or "",
                "episode": "" if item_type == "Audio" else item.get("index_number") if item.get("index_number") is not None else item.get("episode") or "",
            },
            context=context,
        )
        last_queue_response = queue_response
        if int(queue_response.get("status", 0) or 0) != 200:
            message = f"I resolved the media request, but I could not add {_text(item.get('name')) or 'an item'} to the media queue."
            timer.log("response_build")
            return _base_result(
                success=False,
                status="queue_add_failed",
                operation="play",
                intent=resolver.get("intent"),
                query=query,
                message=message,
                jellyfin_id=item.get("id"),
                item=item,
                items=resolver.get("items", []),
                playback_plan=playback_plan,
                media_player=media_player,
                queue_response=queue_response,
            )

    first_item = playback_plan[0]
    timer.log("playback_strategy")
    playback = await async_play_item(
        hass,
        runtime,
        item=first_item,
        media_player=media_player,
        start_position_ticks=start_position_ticks,
    )
    success = bool(playback.get("success", False))
    description = _clean_message(_play_description(resolver, first_item, _text(query)))
    message = (
        f"Playing {description} on {media_player_name}."
        if success
        else f"Queued {len(playback_plan)} item{'s' if len(playback_plan) != 1 else ''}, but playback failed."
    )
    timer.log("response_build")
    return _base_result(
        success=success,
        status="playing" if success else "playback_failed",
        operation="play",
        intent=resolver.get("intent"),
        query=query,
        message=message,
        jellyfin_id=first_item.get("id"),
        item=first_item,
        items=resolver.get("items", []),
        playback_plan=playback_plan,
        media_player=media_player,
        media_player_name=media_player_name,
        queue_response=last_queue_response,
        playback_response=playback,
    )


async def async_media_orchestrator(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    query: str,
    media_player: str = "",
    media_player_display_name: str = "",
    operation: str = "play",
    media_type: str | None = None,
    artist: str = "",
    year: int | None = None,
    series: str = "",
    season: int | None = None,
    episode: int | None = None,
    context: Any = None,
    start_position_ticks: int | None = None,
) -> dict[str, Any]:
    """Resolve a media request, manage the queue, and play or add its plan."""

    timer = _StageTimer()
    requested_operation = _text(operation).lower() or "play"

    # This is not a playlist play/resume: clear the playlist queue origin so
    # the completion hook (card 2) stays a silent no-op for the album and
    # native-queue paths that follow.
    # B4: preserve playlist tracking for insert_next requests (including
    # unsuccessful resolutions) — the playlist_id should survive.
    if requested_operation != "insert_next":
        runtime.queued_playlist_id = None

    requested_player = _text(media_player)
    requested_display = _text(media_player_display_name)
    resolution = await _action(
        hass,
        runtime,
        SERVICE_RESOLVE_MEDIA_PLAYER,
        {
            "media_player": requested_player,
            "query": query,
            "operation": requested_operation,
            "media_type": _text(media_type),
            "artist": _text(artist),
            "series": _text(series),
            "year": year if year is not None else "",
            "season": season if season is not None else "",
            "episode": episode if episode is not None else "",
        },
        context=context,
    )
    if not resolution.get("success", False):
        reason = _text(resolution.get("reason"))
        message = (
            "I found more than one matching media player. Which one would you like me to use?"
            if reason == "explicit_player_ambiguous"
            else "I could not use that media player. Which media player would you like me to use?"
            if reason == "explicit_player_not_found"
            else "Which media player would you like me to use?"
        )
        resolved_type = resolution.get("media_type") or media_type
        return _base_result(
            success=False,
            status="media_player_required",
            operation=requested_operation,
            intent=resolved_type,
            query=resolution.get("query") or query,
            message=message,
            media_type=resolved_type,
            player_resolution=resolution,
        )

    resolved_player = _text(resolution.get("media_player"))
    timer.log("service_entry")
    resolved_player_name = (
        requested_display
        or _requested_entity_display_name(requested_player)
        or _text(resolution.get("media_player_name"))
        or _state_friendly_name(hass, resolved_player)
    )
    resolved_query = _text(resolution.get("query")) or query
    resolved_media_type = _text(resolution.get("media_type")) or _text(media_type) or None
    resolved_artist = _text(resolution.get("artist")) or _text(artist)
    resolved_series = _text(resolution.get("series")) or _text(series)
    resolved_year = _optional_int(resolution.get("year")) or _optional_int(year)
    resolved_season = _optional_int(resolution.get("season")) or _optional_int(season)
    resolved_episode = _optional_int(resolution.get("episode")) or _optional_int(episode)

    # --- Dedicated playlist branch (card 4) --------------------------------------
    # "play the playlist X" / "resume the playlist X" resolve via the
    # dedicated name→id helper (async_resolve_playlist_id) and delegate to
    # the card-3 async_play_playlist / async_resume_playlist flows.
    # Keyed on media_type == "MusicPlaylist" — only ever set by the two
    # dedicated playlist intents; unqualified "play X" (catalog index) is
    # completely unaffected (Q3).
    if resolved_media_type == "MusicPlaylist":
        playlist_resolution = await async_resolve_playlist_id(
            hass,
            runtime,
            query=resolved_query,
            context=context,
        )
        if not playlist_resolution.get("success", False):
            if playlist_resolution.get("status") == "multiple_matches":
                pending_items = [dict(item) for item in playlist_resolution.get("items", []) if isinstance(item, Mapping)]
                runtime.pending_selection = {
                    "items": pending_items,
                    "media_player": resolved_player,
                    "operation": requested_operation,
                    "query": playlist_resolution.get("query", resolved_query),
                    "intent": "MusicPlaylist",
                }
                heading = f'I found {len(pending_items)} possible matches for "{playlist_resolution.get("query", resolved_query)}".'
                choices = _pending_choice_text(pending_items)
                pending_response = f"{heading}\n{choices}\n\nPlease select a number."
                playlist_resolution["message"] = pending_response
            playlist_resolution.setdefault("operation", requested_operation)
            playlist_resolution.setdefault("media_player", resolved_player)
            return playlist_resolution
        playlist_id = _text(playlist_resolution.get("jellyfin_id"))
        if not playlist_id:
            return _base_result(
                success=False,
                status="playlist_not_found",
                operation=requested_operation,
                intent="MusicPlaylist",
                query=resolved_query,
                message=f'I could not find the playlist "{resolved_query}".',
                media_player=resolved_player,
            )
        if requested_operation == "resume":
            return await async_resume_playlist(
                hass,
                runtime,
                playlist_id=playlist_id,
                media_player=resolved_player,
            )
        if requested_operation == "add":
            return await async_append_playlist(
                hass,
                runtime,
                playlist_id=playlist_id,
                media_player=resolved_player,
            )
        return await async_play_playlist(
            hass,
            runtime,
            playlist_id=playlist_id,
            media_player=resolved_player,
        )
    # --- end dedicated playlist branch -------------------------------------------

    # --- MusicGenre branch (T4) ----------------------------------------------------
    # "Play X genre music" resolves via the genre index (T3) and builds a
    # 50-song random playback plan. This is a normal play path (clear +
    # queue + play), NOT an insert-next path.
    if resolved_media_type == "MusicGenre":
        from .search.genre_normalizer import normalize_genre_name

        genre_norm = normalize_genre_name(resolved_query)
        if not genre_norm:
            return _base_result(
                success=False,
                status="genre_not_found",
                operation=requested_operation,
                intent="MusicGenre",
                query=resolved_query,
                message=f'I could not find the genre "{resolved_query}".',
                media_player=resolved_player,
            )

        if runtime.catalog_manager.index is None:
            return _base_result(
                success=False,
                status="not_found",
                operation=requested_operation,
                intent="MusicGenre",
                query=resolved_query,
                message=f'The catalog is not available; no songs found for the genre "{resolved_query}".',
                media_player=resolved_player,
            )

        genre_ids = runtime.catalog_manager.index.ids_for_genre(genre_norm)
        if not genre_ids:
            return _base_result(
                success=False,
                status="genre_empty",
                operation=requested_operation,
                intent="MusicGenre",
                query=resolved_query,
                message=f'There are no songs in Jellyfin for the genre "{resolved_query}".',
                media_player=resolved_player,
            )

        # Fetch full records by id, preserving metadata.
        song_ids = list(genre_ids)  # frozenset → plain sequence
        songs: list[dict[str, Any]] = []
        for song_id in song_ids:
            record = runtime.catalog_manager.index.get(song_id)
            if record is not None:
                songs.append(normalize_jellyfin_item(record.item))

        if not songs:
            return _base_result(
                success=False,
                status="genre_empty",
                operation=requested_operation,
                intent="MusicGenre",
                query=resolved_query,
                message=f'There are no playable songs in Jellyfin for the genre "{resolved_query}".',
                media_player=resolved_player,
            )

        # Build the 50-song playback plan.
        rng = random.SystemRandom()
        if len(songs) >= GENRE_SONG_COUNT:
            selected = rng.sample(songs, GENRE_SONG_COUNT)
        else:
            selected = list(songs)
            rng.shuffle(selected)

        resolver = _base_result(
            success=True,
            status="resolved",
            operation="resolve",
            intent="MusicGenre",
            query=resolved_query,
            message=f"Found {len(selected)} songs in {resolved_query}.",
            jellyfin_id=None,
            item=None,
            items=selected,
            playback_plan=selected,
            media_type="MusicGenre",
        )
        timer.log("catalog_search")

        raw_plan = [dict(item) for item in resolver.get("playback_plan", []) if isinstance(item, Mapping)]
        if not raw_plan:
            return _base_result(
                success=False,
                status="empty_playback_plan",
                operation=requested_operation,
                intent="MusicGenre",
                query=resolved_query,
                message="There are no songs available to play.",
                media_player=resolved_player,
            )

        playback_plan = await _normalize_playback_plan(runtime, raw_plan)
        timer.log("resolve")

        return await _async_execute_playback_plan(
            hass,
            runtime,
            resolver,
            playback_plan,
            operation="play",
            media_player=resolved_player,
            media_player_name=resolved_player_name,
            context=context,
            start_position_ticks=start_position_ticks,
        )
    # --- end MusicGenre branch -----------------------------------------------------

    # --- Series resume/restart branch (Stage 3, BR2) -------------------------------
    # "resume the show X" / "restart the show X" resolve through the same
    # series pipeline and delegate to async_resume_series / async_restart_series.
    # Keyed on media_type == "Series", which only the two dedicated show
    # intents set; unqualified "play X" is unaffected. Multi-match pending
    # selections carry operation + intent="Series" so the container arm
    # re-dispatch preserves the original operation (BR2 — never plain play).
    if resolved_media_type == "Series" and requested_operation in {"resume", "restart"}:
        series_resolution = await async_resolve_media_intent(
            hass,
            runtime,
            query=resolved_query,
            media_type="Series",
            artist=resolved_artist,
            year=resolved_year,
            series=resolved_series,
            season=resolved_season,
            episode=resolved_episode,
            context=context,
        )
        if not series_resolution.get("success", False):
            if series_resolution.get("status") == "multiple_matches":
                pending_items = [
                    {
                        "id": item.get("id"),
                        "name": item.get("name"),
                        "type": "Series",
                        "year": item.get("year"),
                        "artist_name": item.get("artist_name"),
                        "album": item.get("album"),
                        "album_artist": item.get("album_artist"),
                    }
                    for item in series_resolution.get("items", [])
                ]
                runtime.pending_selection = {
                    "items": pending_items,
                    "media_player": resolved_player,
                    "operation": requested_operation,
                    "query": series_resolution.get("query", resolved_query),
                    "intent": "Series",
                }
                lines = [
                    f'I found {len(pending_items)} possible matches for "{series_resolution.get("query", resolved_query)}".',
                    # B3: same-named candidates need distinguishing metadata
                    # (production year) in the selection prompt.
                    *[
                        f"{n}. {item['name']}"
                        + (f" ({item['year']})" if item.get("year") else "")
                        for n, item in enumerate(pending_items, start=1)
                    ],
                    "Please select a number.",
                ]
                pending_response = _base_result(
                    success=True,
                    status="pending_selection",
                    operation=requested_operation,
                    intent="Series",
                    query=runtime.pending_selection["query"],
                    message="\n".join(lines),
                    items=pending_items,
                    media_player=resolved_player,
                )
                return pending_response
            series_resolution.setdefault("operation", requested_operation)
            series_resolution.setdefault("media_player", resolved_player)
            return series_resolution
        resolved_series_id = _text(series_resolution.get("jellyfin_id"))
        if not resolved_series_id:
            return _base_result(
                success=False,
                status="series_not_found",
                operation=requested_operation,
                intent="Series",
                query=resolved_query,
                message=f'I could not find the series "{resolved_query}" in Jellyfin.',
                media_player=resolved_player,
            )
        if requested_operation == "restart":
            return await async_restart_series(
                hass,
                runtime,
                series_id=resolved_series_id,
                media_player=resolved_player,
                context=context,
            )
        return await async_resume_series(
            hass,
            runtime,
            series_id=resolved_series_id,
            media_player=resolved_player,
            context=context,
        )
    # --- end Series resume/restart branch -------------------------------------------

    # "Resume" re-uses the existing album search/resolution pipeline (D4/D6):
    # resolve the requested album to a Jellyfin id, then delegate to the
    # resume_album path, which builds the filtered (uncompleted) queue and
    # plays the first remaining track at 0:00.
    if requested_operation == "resume":
        resume_resolution = await async_resolve_media_intent(
            hass,
            runtime,
            query=resolved_query,
            media_type="MusicAlbum",
            artist=resolved_artist,
            year=resolved_year,
            series=resolved_series,
            season=resolved_season,
            episode=resolved_episode,
            reset_album_tracking=False,
            context=context,
        )
        if not resume_resolution.get("success", False):
            if resume_resolution.get("status") == "multiple_matches":
                pending_items = [dict(item) for item in resume_resolution.get("items", []) if isinstance(item, Mapping)]
                runtime.pending_selection = {
                    "items": pending_items,
                    "media_player": resolved_player,
                    "operation": requested_operation,
                    "query": resume_resolution.get("query", resolved_query),
                    "intent": resume_resolution.get("intent") or resume_resolution.get("media_type") or "MusicAlbum",
                }
                heading = f'I found {len(pending_items)} possible matches for "{resume_resolution.get("query", resolved_query)}".'
                choices = _pending_choice_text(pending_items)
                pending_response = f"{heading}\n{choices}\n\nPlease select a number."
                return _base_result(
                    success=False,
                    status=_text(resume_resolution.get("status")),
                    operation=requested_operation,
                    intent=resume_resolution.get("intent"),
                    query=resume_resolution.get("query", resolved_query),
                    message=pending_response,
                    item=resume_resolution.get("item"),
                    items=pending_items,
                    media_player=resolved_player,
                    media_type=resume_resolution.get("media_type"),
                )
            resume_resolution.setdefault("operation", requested_operation)
            resume_resolution.setdefault("media_player", resolved_player)
            return resume_resolution
        album_id = _text(resume_resolution.get("jellyfin_id"))
        if not album_id:
            return _base_result(
                success=False,
                status="album_not_found",
                operation=requested_operation,
                intent="MusicAlbum",
                query=resolved_query,
                message=f'I could not find the album "{resolved_query}" to resume.',
                media_player=resolved_player,
            )
        resume_result = await async_resume_album(
            hass,
            runtime,
            album_id=album_id,
            media_player=resolved_player,
            context=context,
        )
        resume_result.setdefault("operation", requested_operation)
        resume_result.setdefault("media_player", resolved_player)
        return resume_result

    resolver = await async_resolve_media_intent(
        hass,
        runtime,
        query=resolved_query,
        media_type=resolved_media_type,
        artist=resolved_artist,
        year=resolved_year,
        series=resolved_series,
        season=resolved_season,
        episode=resolved_episode,
        context=context,
    )
    timer.log("catalog_search")
    if not resolver.get("success", False):
        if resolver.get("status") == "confirmation_required":
            confirmation = resolver.get("confirmation")
            if isinstance(confirmation, Mapping):
                pending_item = dict(confirmation)
                runtime.pending_selection = {
                    "items": [pending_item],
                    "media_player": resolved_player,
                    "operation": requested_operation,
                    "query": resolver.get("query", query),
                    "intent": (
                        resolver.get("intent")
                        or resolver.get("media_type")
                        or _text(media_type)
                    ),
                }
                description = _pending_direct_description(pending_item)
                pending_response = (
                    f"I found {description}. Did you mean that? "
                    'Say "select number one" to confirm.'
                )
                return _base_result(
                    success=False,
                    status="confirmation_required",
                    operation=requested_operation,
                    intent=resolver.get("intent"),
                    query=resolver.get("query", query),
                    message=pending_response,
                    item=pending_item,
                    items=[pending_item],
                    media_player=resolved_player,
                    media_type=resolver.get("media_type"),
                    confirmation=pending_item,
                )
        if resolver.get("status") in {"multiple_matches", "multiple_series_matches"}:
            pending_items = [dict(item) for item in resolver.get("items", []) if isinstance(item, Mapping)]
            runtime.pending_selection = {
                "items": pending_items,
                "media_player": resolved_player,
                "operation": requested_operation,
                "query": resolver.get("query", query),
                "intent": resolver.get("intent") or resolver.get("media_type") or _text(media_type),
            }
            heading = f'I found {len(pending_items)} possible matches for "{resolver.get("query", query)}".'
            choices = _pending_choice_text(pending_items)
            pending_response = f"{heading}\n{choices}\n\nPlease select a number."
            return _base_result(
                success=False,
                status=_text(resolver.get("status")),
                operation=requested_operation,
                intent=resolver.get("intent"),
                query=resolver.get("query", query),
                message=pending_response,
                jellyfin_id=resolver.get("jellyfin_id"),
                item=resolver.get("item"),
                items=pending_items,
                media_player=resolved_player,
                media_type=resolver.get("media_type"),
                season=resolver.get("season"),
                episode=resolver.get("episode"),
            )
        result = dict(resolver)
        result.setdefault("operation", requested_operation)
        result.setdefault("media_player", resolved_player)
        return result

    raw_plan = [dict(item) for item in resolver.get("playback_plan", []) if isinstance(item, Mapping)]
    if not raw_plan:
        action_wording = "add to the queue" if requested_operation == "add" else "play"
        message = f"I resolved the media request, but there are no items available to {action_wording}."
        return _base_result(
            success=False,
            status="empty_playback_plan",
            operation=requested_operation,
            intent=resolver.get("intent"),
            query=resolver.get("query"),
            message=message,
            jellyfin_id=resolver.get("jellyfin_id"),
            item=resolver.get("item"),
            items=resolver.get("items", []),
            media_player=resolved_player,
        )

    playback_plan = await _normalize_playback_plan(runtime, raw_plan)
    timer.log("resolve")

    return await _async_execute_playback_plan(
        hass,
        runtime,
        resolver,
        playback_plan,
        operation=requested_operation,
        media_player=resolved_player,
        media_player_name=resolved_player_name,
        context=context,
        start_position_ticks=start_position_ticks,
    )


def _pending_direct_description(item: Mapping[str, Any]) -> str:
    item_type = _text(item.get("type"))
    name = _text(item.get("name")) or "the requested media"
    if item_type == "Episode":
        description = name
        if _text(item.get("series_name")):
            description += f" from {_text(item.get('series_name'))}"
        if item.get("season_number") is not None:
            description += f", Season {item.get('season_number')}"
        if item.get("episode_number") is not None:
            description += f", Episode {item.get('episode_number')}"
        return description
    if item_type == "Audio":
        description = name
        artist = _text(item.get("artist_name")) or _text(item.get("album_artist"))
        if artist:
            description += f" by {artist}"
        if _text(item.get("album")):
            description += f" from {_text(item.get('album'))}"
        return description
    if item_type == "MusicVideo":
        description = name
        artist = _text(item.get("artist_name")) or _text(item.get("album_artist"))
        if artist:
            description += f" by {artist}"
        return description
    if item.get("year"):
        return f"{name} ({item.get('year')})"
    return name


async def async_play_pending_media(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    selection: int,
    context: Any = None,
) -> dict[str, Any]:
    """Resume one pending multiple-match request by selection number."""

    pending = runtime.pending_selection if isinstance(runtime.pending_selection, Mapping) else {}
    pending_items_raw = pending.get("items", []) if isinstance(pending, Mapping) else []
    pending_items = [dict(item) for item in pending_items_raw if isinstance(item, Mapping)] if isinstance(pending_items_raw, list) else []
    pending_player = _text(pending.get("media_player")) if isinstance(pending, Mapping) else ""
    pending_operation = _text(pending.get("operation")).lower() if isinstance(pending, Mapping) else "play"
    if pending_operation not in {"play", "add", "resume", "insert_next", "restart"}:
        pending_operation = "play"

    # Not a playlist play/resume: clear the origin so the completion hook
    # stays a silent no-op for the album/native-queue paths. B4: preserve
    # the playlist origin for insert_next requests (including unsuccessful
    # resolutions) — the pending branch calls
    # ``async_queue_insert_next_item`` directly and never re-enters
    # ``async_media_orchestrator``, so its ``:1680`` guard is bypassed;
    # clear here only when the pending operation is not insert_next.
    if pending_operation != "insert_next":
        runtime.queued_playlist_id = None
    pending_query = _text(pending.get("query")) if isinstance(pending, Mapping) else ""
    pending_intent = _text(pending.get("intent")) if isinstance(pending, Mapping) else ""
    try:
        selected_number = int(selection)
    except (TypeError, ValueError):
        selected_number = 0

    if not pending_items or pending_player in {"", "unknown", "unavailable"}:
        return _base_result(
            success=False,
            status="no_pending_selection",
            operation=pending_operation,
            intent=pending_intent or None,
            query=pending_query or None,
            message="There is no pending media selection.",
            media_player=pending_player,
        )
    if selected_number < 1 or selected_number > len(pending_items):
        message = f"Selection {selected_number} is not one of the available media results."
        result = _base_result(
            success=False,
            status="invalid_selection",
            operation=pending_operation,
            intent=pending_intent or None,
            query=pending_query or None,
            message=message,
            media_player=pending_player,
        )
        result["pending_items"] = pending_items
        return result

    selected_id = _text(pending_items[selected_number - 1].get("id"))
    if not selected_id:
        message = f"Selection {selected_number} is not one of the available media results."
        return _base_result(
            success=False,
            status="invalid_selection",
            operation=pending_operation,
            intent=pending_intent or None,
            query=pending_query or None,
            message=message,
            media_player=pending_player,
            pending_items=pending_items,
        )

    try:
        raw = await async_get_native_item(runtime, selected_id)
    except Exception as err:
        return _base_result(
            success=False,
            status="item_lookup_failed",
            operation=pending_operation,
            intent=pending_intent or None,
            query=pending_query or None,
            message="I could not retrieve the selected media item from Jellyfin.",
            jellyfin_id=selected_id,
            media_player=pending_player,
            item_response={"error": str(err)},
        )
    if not raw.get("Id") or not raw.get("Name") or not raw.get("Type"):
        return _base_result(
            success=False,
            status="item_lookup_failed",
            operation=pending_operation,
            intent=pending_intent or None,
            query=pending_query or None,
            message="I could not retrieve the selected media item from Jellyfin.",
            jellyfin_id=selected_id,
            media_player=pending_player,
            item_response={"item": dict(raw)},
        )

    item = normalize_jellyfin_item(raw)
    selected_type = _text(item.get("type"))
    selected_type_key = selected_type.lower()
    selected_name = _text(item.get("name"))
    if selected_type_key == "musicalbum":
        # Resolve the chosen album by its authoritative `selected_id` via the
        # resolver's musicalbum arm (SERVICE_GET_ALBUM_TRACKS), never
        # re-entering the catalog search. The by-ID path is type-agnostic by
        # design for reuse by other container types in a future fix.
        if pending_operation == "resume":
            # Resume: resolve by `selected_id` and hand off to
            # ``async_resume_album`` (first-unplayed-track resume). No
            # ``reset_album_tracking`` — a resume that reset tracking
            # would be indistinguishable from play.
            result = await async_resume_album(
                hass,
                runtime,
                album_id=selected_id,
                media_player=pending_player,
                context=context,
            )
            if pending_query:
                result["query"] = pending_query
            if pending_intent:
                result["intent"] = pending_intent
            if result.get("success", False):
                runtime.pending_selection = None
            return result
        pending_item = pending_items[selected_number - 1]
        album_artist = _text(item.get("artist_name")) or _text(item.get("album_artist"))
        album_year = _optional_int(pending_item.get("year"))
        if album_year is None:
            album_year = _optional_int(item.get("year"))
        resolver = await async_resolve_media_intent(
            hass,
            runtime,
            query=selected_name,
            media_type="MusicAlbum",
            artist=album_artist,
            year=album_year,
            album_id=selected_id,
            reset_album_tracking=True,
            context=context,
        )
        if not resolver.get("success", False):
            # F3: explicit assignment, not setdefault. The resolver's
            # ``_base_result`` already sets ``operation="resolve"`` and
            # ``media_player=None``; overwriting both here carries the
            # pending context into the returned result.
            resolver["operation"] = pending_operation
            resolver["media_player"] = pending_player
            result = dict(resolver)
            if pending_query:
                result["query"] = pending_query
            if pending_intent:
                result["intent"] = pending_intent
            return result
        raw_plan = [dict(p) for p in resolver.get("playback_plan", []) if isinstance(p, Mapping)]
        if not raw_plan:
            result = _base_result(
                success=False,
                status="empty_playback_plan",
                operation=pending_operation,
                intent="MusicAlbum",
                query=selected_name,
                message="I resolved the media request, but there are no items available to play.",
                jellyfin_id=selected_id,
                item=item,
                items=[item],
                media_player=pending_player,
            )
            if pending_query:
                result["query"] = pending_query
            if pending_intent:
                result["intent"] = pending_intent
            return result
        playback_plan = await _normalize_playback_plan(runtime, raw_plan)
        pending_player_name = _state_friendly_name(hass, pending_player)
        # F4: route the add/play tail through the shared helper so the
        # pending arm and the orchestrator share one queue/prepare/clear/
        # add/play implementation.
        result = await _async_execute_playback_plan(
            hass,
            runtime,
            resolver,
            playback_plan,
            operation=pending_operation,
            media_player=pending_player,
            media_player_name=pending_player_name,
            context=context,
        )
        if pending_query:
            result["query"] = pending_query
        if pending_intent:
            result["intent"] = pending_intent
        if result.get("success", False):
            runtime.pending_selection = None
        return result

    # B3: numbered Series resume/restart selections dispatch directly by
    # `selected_id` -- never re-searching by title/year, which would make
    # same-named candidates indistinguishable downstream.
    if selected_type_key == "series" and pending_operation in ("resume", "restart"):
        if pending_operation == "resume":
            result = await async_resume_series(
                hass,
                runtime,
                series_id=selected_id,
                media_player=pending_player,
                context=context,
            )
        else:
            result = await async_restart_series(
                hass,
                runtime,
                series_id=selected_id,
                media_player=pending_player,
                context=context,
            )
        if pending_query:
            result["query"] = pending_query
        if pending_intent:
            result["intent"] = pending_intent
        if result.get("success", False):
            runtime.pending_selection = None
        return result

    if selected_type_key in _CONTAINER_ITEM_TYPES:
        result = await async_media_orchestrator(
            hass,
            runtime,
            query=selected_name,
            media_player=pending_player,
            operation=pending_operation,
            media_type=pending_intent or selected_type,
            artist=(
                _text(item.get("artist_name")) or _text(item.get("album_artist"))
                if selected_type_key == "musicalbum"
                else ""
            ),
            year=_optional_int(item.get("year")),
            context=context,
        )
        if pending_query:
            result["query"] = pending_query
        if pending_intent:
            result["intent"] = pending_intent
        if result.get("success", False):
            runtime.pending_selection = None
        return result

    if selected_type not in _PLAYABLE_ITEM_TYPES:
        message = f"I found {selected_name}, but that type of item cannot be queued directly."
        return _base_result(
            success=False,
            status="not_playable",
            operation=pending_operation,
            intent=selected_type,
            query=pending_query or None,
            message=message,
            jellyfin_id=selected_id,
            item=item,
            items=[item],
            media_player=pending_player,
        )

    playback_plan = [item]
    if pending_operation == "add":
        response = await _action(
            hass,
            runtime,
            SERVICE_QUEUE_ADD,
            {
                "media_player": pending_player,
                "id": selected_id,
                "name": selected_name,
                "type": selected_type,
                "artist": _text(item.get("artist_name")) or _text(item.get("album_artist")),
                "album": _text(item.get("album")),
                "series": _text(item.get("series_name")),
                "season": item.get("season_number") if item.get("season_number") is not None else "",
                "episode": item.get("episode_number") if item.get("episode_number") is not None else "",
            },
            context=context,
        )
        body = response.get("content") if isinstance(response.get("content"), Mapping) else {}
        if int(response.get("status", 0) or 0) != 200 or not body.get("success", False):
            message = f"I found {selected_name}, but I could not add it to the media queue."
            return _base_result(
                success=False,
                status="queue_add_failed",
                operation="add",
                intent=selected_type,
                query=pending_query or None,
                message=message,
                jellyfin_id=selected_id,
                item=item,
                items=[item],
                playback_plan=playback_plan,
                media_player=pending_player,
                queue_response=response,
            )
        runtime.pending_selection = None
        description = selected_name + (f" ({item.get('year')})" if item.get("year") else "")
        message = f"Added {description} to the queue for {_state_friendly_name(hass, pending_player)}."
        return _base_result(
            success=True,
            status="added",
            operation="add",
            intent=selected_type,
            query=pending_query or None,
            message=message,
            jellyfin_id=selected_id,
            item=item,
            items=[item],
            playback_plan=playback_plan,
            media_player=pending_player,
            queue_response=response,
        )

    if pending_operation == "insert_next":
        insert_result = await async_queue_insert_next_item(
            hass,
            runtime,
            item=item,
            media_player=pending_player,
        )
        if not insert_result.get("success", False):
            message = f"I found {selected_name}, but I could not insert it next in the queue."
            return _base_result(
                success=False,
                status="queue_insert_failed",
                operation="insert_next",
                intent=selected_type,
                query=pending_query or None,
                message=message,
                jellyfin_id=selected_id,
                item=item,
                items=[item],
                playback_plan=playback_plan,
                media_player=pending_player,
            )
        runtime.pending_selection = None
        message = f"Inserted {selected_name} next in the queue for {_state_friendly_name(hass, pending_player)}."
        return _base_result(
            success=True,
            status="inserted",
            operation="insert_next",
            intent=selected_type,
            query=pending_query or None,
            message=message,
            jellyfin_id=selected_id,
            item=item,
            items=[item],
            playback_plan=playback_plan,
            media_player=pending_player,
        )

    session = await async_prepare_play_session(hass, runtime, media_player=pending_player)
    if not session.get("success", False):
        message = f"I found {selected_name}, but I could not reset the repeat settings for {_state_friendly_name(hass, pending_player)}."
        return _base_result(
            success=False,
            status="repeat_reset_failed",
            operation="play",
            intent=selected_type,
            query=pending_query or None,
            message=message,
            jellyfin_id=selected_id,
            item=item,
            items=[item],
            playback_plan=playback_plan,
            media_player=pending_player,
            repeat_reset_response=session,
        )

    clear_response = await _action(
        hass,
        runtime,
        SERVICE_QUEUE_CLEAR,
        {"media_player": pending_player},
        context=context,
    )
    if int(clear_response.get("status", 0) or 0) != 200:
        return _base_result(
            success=False,
            status="queue_clear_failed",
            operation="play",
            intent=selected_type,
            query=pending_query or None,
            message=f"I found {selected_name}, but I could not clear the media queue.",
            jellyfin_id=selected_id,
            item=item,
            items=[item],
            playback_plan=playback_plan,
            media_player=pending_player,
            queue_response=clear_response,
        )
    queue_response = await _action(
        hass,
        runtime,
        SERVICE_QUEUE_ADD,
        {
            "media_player": pending_player,
            "id": selected_id,
            "name": selected_name,
            "type": selected_type,
            "artist": _text(item.get("artist_name")) or _text(item.get("album_artist")),
            "album": _text(item.get("album")),
            "series": _text(item.get("series_name")),
            "season": item.get("season_number") if item.get("season_number") is not None else "",
            "episode": item.get("episode_number") if item.get("episode_number") is not None else "",
        },
        context=context,
    )
    body = queue_response.get("content") if isinstance(queue_response.get("content"), Mapping) else {}
    if int(queue_response.get("status", 0) or 0) != 200 or not body.get("success", False):
        return _base_result(
            success=False,
            status="queue_add_failed",
            operation="play",
            intent=selected_type,
            query=pending_query or None,
            message=f"I found {selected_name}, but I could not add it to the media queue.",
            jellyfin_id=selected_id,
            item=item,
            items=[item],
            playback_plan=playback_plan,
            media_player=pending_player,
            queue_response=queue_response,
        )
    playback = await async_play_item(hass, runtime, item=item, media_player=pending_player)
    success = bool(playback.get("success", False))
    if success:
        runtime.pending_selection = None
    description = _clean_message(_pending_direct_description(item))
    message = (
        f"Playing {description} on {_state_friendly_name(hass, pending_player)}."
        if success
        else f"I found {selected_name}, but playback failed."
    )
    return _base_result(
        success=success,
        status="playing" if success else "playback_failed",
        operation="play",
        intent=selected_type,
        query=pending_query or None,
        message=message,
        jellyfin_id=selected_id,
        item=item,
        items=[item],
        playback_plan=playback_plan,
        media_player=pending_player,
        queue_response=queue_response,
        playback_response=playback,
    )


async def async_resume_pending_media_request(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    media_player: str,
    context: Any = None,
) -> dict[str, Any]:
    """Resume the media or queue request waiting for a player selection."""

    pending = await _action(
        hass,
        runtime,
        SERVICE_RESUME_MEDIA_REQUEST,
        {"media_player": media_player},
        context=context,
    )
    if not pending.get("success", False):
        message = (
            "That media player is not available."
            if pending.get("status") == "invalid_media_player"
            else "There is no media request waiting for a player."
        )
        return _base_result(
            success=False,
            status=_text(pending.get("status")) or "no_pending_media_request",
            operation="resume",
            intent=None,
            query=None,
            message=message,
            media_player=media_player,
        )

    operation = _text(pending.get("operation")) or "play"
    if operation in QUEUE_PLAYER_OPERATIONS:
        return await async_queue_command(
            hass,
            runtime,
            operation=operation,
            media_player=_text(pending.get("media_player")),
            media_player_display_name=_text(pending.get("media_player_name")),
            context=context,
        )
    return await async_media_orchestrator(
        hass,
        runtime,
        query=_text(pending.get("query")),
        media_player=_text(pending.get("media_player")),
        media_player_display_name=_text(pending.get("media_player_name")),
        operation=operation,
        media_type=_text(pending.get("media_type")) or None,
        artist=_text(pending.get("artist")),
        year=_optional_int(pending.get("year")),
        series=_text(pending.get("series")),
        season=_optional_int(pending.get("season")),
        episode=_optional_int(pending.get("episode")),
        context=context,
    )


async def async_resume_album(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    album_id: str,
    media_player: str,
    context: Any = None,
) -> dict[str, Any]:
    """Resume a partially completed album from the first unplayed track."""

    # Not a playlist play/resume; clear the origin so the Q6 repeat-wrap
    # reset and the playlist completion hook do not touch the playlist store.
    runtime.queued_playlist_id = None

    album_store = runtime.album_tracking_store
    user_id = runtime.user_id

    # Fetch the full album track plan.
    response = await _action(
        hass,
        runtime,
        SERVICE_GET_ALBUM_TRACKS,
        {"album_id": album_id},
        context=context,
    )
    status = int(response.get("status", 0) or 0)
    album_items = _raw_items(response)
    if status != 200:
        return _base_result(
            success=False,
            status="album_lookup_failed",
            operation="resume_album",
            intent="MusicAlbum",
            query=None,
            message=f"I could not retrieve the album tracks from Jellyfin.",
            jellyfin_id=album_id,
            media_player=media_player,
            http_status=status,
        )
    if not album_items:
        return _base_result(
            success=False,
            status="album_empty",
            operation="resume_album",
            intent="MusicAlbum",
            query=None,
            message="That album has no playable tracks in Jellyfin.",
            jellyfin_id=album_id,
            media_player=media_player,
        )

    # Determine completed track IDs from the album tracking store.
    completed_ids: frozenset[str] = frozenset()
    if album_store is not None and user_id:
        try:
            completed_ids = album_store.completed_ids(user_id, album_id)
        except Exception:
            _LOGGER.debug(
                "Album tracking: completed_ids failed for %s; continuing",
                album_id,
                exc_info=True,
            )

    # Build the full plan, then filter out already-completed tracks.
    full_plan = [
        _album_track_item(
            raw,
            album_name=_text(raw.get("Album")) or "Album",
            album_artist_name=_text(raw.get("AlbumArtist")) or _text(",".join(raw.get("Artists") or [])) if isinstance(raw.get("Artists"), Sequence) else "",
        )
        for raw in album_items
    ]
    plan = [
        item for item in full_plan
        if _text(item.get("id")) not in completed_ids
    ]

    if not plan:
        return _base_result(
            success=False,
            status="album_complete",
            operation="resume_album",
            intent="MusicAlbum",
            query=None,
            message="All tracks in this album are already complete.",
            jellyfin_id=album_id,
            media_player=media_player,
            total_tracks=len(full_plan),
            completed_tracks=len(completed_ids),
        )

    # Enact the play tail: prepare session, clear queue, add remaining tracks,
    # play the first remaining track at 0:00 (no start_position_ticks).
    session = await async_prepare_play_session(hass, runtime, media_player=media_player)
    if not session.get("success", False):
        return _base_result(
            success=False,
            status="repeat_reset_failed",
            operation="resume_album",
            intent="MusicAlbum",
            query=None,
            message=f"I could not reset the repeat settings for {_state_friendly_name(hass, media_player)}.",
            jellyfin_id=album_id,
            media_player=media_player,
            repeat_reset_response=session,
        )

    clear_response = await _action(
        hass,
        runtime,
        SERVICE_QUEUE_CLEAR,
        {"media_player": media_player},
        context=context,
    )
    if int(clear_response.get("status", 0) or 0) != 200:
        return _base_result(
            success=False,
            status="queue_clear_failed",
            operation="resume_album",
            intent="MusicAlbum",
            query=None,
            message="I could not clear the media queue.",
            jellyfin_id=album_id,
            media_player=media_player,
            queue_response=clear_response,
        )

    last_queue_response: dict[str, Any] = clear_response
    for item in plan:
        item_type = _text(item.get("type"))
        queue_response = await _action(
            hass,
            runtime,
            SERVICE_QUEUE_ADD,
            {
                "media_player": media_player,
                "id": _text(item.get("id")),
                "name": _text(item.get("name")),
                "type": item_type,
                "artist": _text(item.get("artist_name")) or _text(item.get("album_artist")),
                "album": _text(item.get("album")),
                "series": "",
                "season": "",
                "episode": "",
            },
            context=context,
        )
        last_queue_response = queue_response
        if int(queue_response.get("status", 0) or 0) != 200:
            return _base_result(
                success=False,
                status="queue_add_failed",
                operation="resume_album",
                intent="MusicAlbum",
                query=None,
                message=f"I could not add {_text(item.get('name')) or 'a track'} to the media queue.",
                jellyfin_id=item.get("id"),
                item=item,
                media_player=media_player,
                queue_response=queue_response,
            )

    first_item = plan[0]
    playback = await async_play_item(
        hass,
        runtime,
        item=first_item,
        media_player=media_player,
    )
    success = bool(playback.get("success", False))
    description = _clean_message(_pending_direct_description(first_item))
    message = (
        f"Resuming album: playing {description} on {_state_friendly_name(hass, media_player)}."
        if success
        else f"Queued {len(plan)} remaining track{'s' if len(plan) != 1 else ''}, but playback failed."
    )
    return _base_result(
        success=success,
        status="playing" if success else "playback_failed",
        operation="resume_album",
        intent="MusicAlbum",
        query=None,
        message=message,
        jellyfin_id=first_item.get("id"),
        item=first_item,
        playback_plan=plan,
        media_player=media_player,
        total_tracks=len(full_plan),
        completed_tracks=len(completed_ids),
        remaining_tracks=len(plan),
        queue_response=last_queue_response,
        playback_response=playback,
    )


def _episode_order_from_raw(raw: Mapping[str, Any]) -> tuple[float, ...] | None:
    """Chronological (season, episode) ordering key for one raw episode.

    Mirrors ``advancement._episode_order``: either number missing or
    non-numeric yields ``None``, which degrades pointer comparisons to
    unconditional replacement.
    """
    parts: list[float] = []
    for key in ("ParentIndexNumber", "IndexNumber"):
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        parts.append(float(value))
    return tuple(parts) or None


def _series_resume_target(
    plan: Sequence[Mapping[str, Any]],
    completed_ids: frozenset[str],
    pointer_episode_id: str | None,
) -> tuple[int | None, str]:
    """Pure resume-target selection (§2.3).

    ``plan`` is the full chronologically ordered episode plan. Returns
    ``(target_index, status)``: ``("target")`` with the index of the episode
    to resume from, ``series_complete`` when every episode is completed, or
    ``series_progress_at_end`` when the pointer sits at/past the last
    remaining episode (stale pointer or removed episodes). Queueing and
    selection never move the pointer (BR4); only the advancement hooks do.
    """
    ids = [_text(item.get("id")) or "" for item in plan]
    if not ids:
        return None, "series_complete"
    if pointer_episode_id and pointer_episode_id in ids:
        pointer_index = ids.index(pointer_episode_id)
        if ids[pointer_index] not in completed_ids:
            return pointer_index, "target"
        for index in range(pointer_index + 1, len(ids)):
            if ids[index] not in completed_ids:
                return index, "target"
    else:
        # No pointer, or the pointer episode was removed: fall back to the
        # first uncompleted episode (consistent-state path is pointer None
        # with an empty completed set, i.e. episode 1).
        for index, episode_id in enumerate(ids):
            if episode_id not in completed_ids:
                return index, "target"
    if all(episode_id in completed_ids for episode_id in ids):
        return None, "series_complete"
    return None, "series_progress_at_end"


def _owns_restart_cycle(runtime: JellyfinAssistRuntime, media_player: str) -> bool:
    """Return whether ``media_player`` owns the active restart cycle (B2)."""
    return getattr(runtime, "restart_cycle_media_player", None) == media_player


async def _async_clear_restart_cycle_persisted(
    runtime: JellyfinAssistRuntime, media_player: str
) -> None:
    """Best-effort clear of the persisted ``(user, player)`` restart cycle."""
    store = runtime.series_tracking_store
    if store is None or not runtime.user_id:
        return
    try:
        await store.clear_restart_cycle(runtime.user_id, media_player)
    except Exception:
        _LOGGER.debug(
            "Series tracking: restart-cycle clear failed for %s; continuing",
            media_player,
            exc_info=True,
        )


async def _async_set_restart_cycle_persisted(
    runtime: JellyfinAssistRuntime, media_player: str, episode_ids: frozenset[str]
) -> None:
    """Best-effort persist of the BR1 cycle for ``(user, player)`` (B2)."""
    store = runtime.series_tracking_store
    if store is None or not runtime.user_id:
        return
    try:
        await store.set_restart_cycle(runtime.user_id, media_player, episode_ids)
    except Exception:
        _LOGGER.debug(
            "Series tracking: restart-cycle persist failed for %s; continuing",
            media_player,
            exc_info=True,
        )


def _drop_restart_cycle_episode(
    runtime: JellyfinAssistRuntime, media_player: str, episode_id: str
) -> None:
    """Remove one episode from the in-memory cycle (owning player only, B2).

    The resumed episode leaves the 0:00 forcing set so it continues from
    its actual partial position; every other cycle episode keeps it. When
    the cycle empties, the owner is released with it.
    """
    if not _owns_restart_cycle(runtime, media_player):
        return
    remaining = frozenset(runtime.restart_cycle_episode_ids) - {episode_id}
    runtime.restart_cycle_episode_ids = remaining
    if not remaining:
        runtime.restart_cycle_media_player = None


async def _async_drop_restart_cycle_episode_persisted(
    runtime: JellyfinAssistRuntime, media_player: str, episode_id: str
) -> None:
    """Best-effort removal of one episode from the persisted cycle (B2)."""
    store = runtime.series_tracking_store
    if store is None or not runtime.user_id:
        return
    try:
        persisted = store.restart_cycle_ids(runtime.user_id, media_player)
        if episode_id in persisted:
            await store.set_restart_cycle(
                runtime.user_id, media_player, persisted - {episode_id}
            )
    except Exception:
        _LOGGER.debug(
            "Series tracking: restart-cycle episode drop failed for %s; "
            "continuing",
            media_player,
            exc_info=True,
        )


async def _async_fetch_series_episodes(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    series_id: str,
    *,
    context: Any = None,
) -> tuple[list[Mapping[str, Any]], str | None]:
    """Fetch the full ordered episode list for one series (§2.2).

    Returns ``(items, failure_status)``. ``failure_status`` is ``None`` on
    success; otherwise ``series_lookup_failed`` (query error or non-200) or
    ``series_list_unavailable`` — the returned items disagree with the API
    total, no usable total is present, or an episode Id is invalid/duplicated
    (B5: positive completeness evidence is required). Amendment 7: a
    retrieval failure is never reported as success and never truncated into
    a partial plan.
    """
    try:
        response = await _action(
            hass,
            runtime,
            SERVICE_SEARCH_SERIES,
            {"series_id": series_id},
            context=context,
        )
    except Exception:
        _LOGGER.debug(
            "Series tracking: episode query failed for %s", series_id, exc_info=True
        )
        return [], "series_lookup_failed"
    if int(response.get("status", 0) or 0) != 200:
        return [], "series_lookup_failed"
    content = response.get("content")
    if not isinstance(content, Mapping):
        return [], "series_lookup_failed"
    items = content.get("Items")
    if not isinstance(items, list):
        return [], "series_lookup_failed"
    raw_items = [item for item in items if isinstance(item, Mapping)]
    total = content.get("TotalRecordCount")
    if isinstance(total, (int, float)) and not isinstance(total, bool):
        if int(total) != len(raw_items):
            _LOGGER.debug(
                "Series tracking: episode list for %s is incomplete (%s of %s)",
                series_id,
                len(raw_items),
                int(total),
            )
            return [], "series_list_unavailable"
    else:
        # B5: a missing/invalid total is NOT positive evidence of
        # completeness -- refuse rather than act on a possibly partial list.
        _LOGGER.debug(
            "Series tracking: episode list for %s has no usable total (%r)",
            series_id,
            total,
        )
        return [], "series_list_unavailable"
    # B5: positive evidence the list is valid: every item carries a usable,
    # unique episode Id, and the episode metadata supports plan
    # construction -- a missing name or a non-numeric season/episode number
    # makes the item unplayable and crashes construction, so it is refused
    # with the same controlled status BEFORE any tracking/queue mutation.
    seen_ids: set[str] = set()
    for item in raw_items:
        item_id = _text(item.get("Id"))
        if not item_id or item_id in seen_ids:
            _LOGGER.debug(
                "Series tracking: episode list for %s contains an invalid/duplicate Id",
                series_id,
            )
            return [], "series_list_unavailable"
        seen_ids.add(item_id)
        for key in ("ParentIndexNumber", "IndexNumber"):
            value = item.get(key)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, (int, float))
            ):
                _LOGGER.debug(
                    "Series tracking: episode list for %s contains malformed "
                    "episode metadata",
                    series_id,
                )
                return [], "series_list_unavailable"
        if not _text(item.get("Name")):
            _LOGGER.debug(
                "Series tracking: episode list for %s contains an episode "
                "without a name",
                series_id,
            )
            return [], "series_list_unavailable"
    return raw_items, None


async def _async_seed_series_record(
    runtime: JellyfinAssistRuntime,
    series_id: str,
    raw_items: Sequence[Mapping[str, Any]],
) -> None:
    """One-time UserData bootstrap per user/series (BR3/§2.5).

    Seeded completed = ``UserData.Played``; seeded pointer = the
    chronologically furthest episode with ``Played`` or
    ``PlaybackPositionTicks > 0``. Skipped when a record already exists —
    including the initialized-but-empty record a restart writes (BR1), which
    must never be re-seeded from prior Jellyfin history. Best-effort: an
    unseeded series simply resumes from episode 1 until the advancement
    hooks record progress. Out-of-JMA playback is NOT continuously
    synchronized (documented limitation, BR3).
    """
    store = runtime.series_tracking_store
    user_id = runtime.user_id
    if store is None or not user_id:
        return
    try:
        if store.has_record(user_id, series_id):
            return
    except Exception:
        _LOGGER.debug(
            "Series tracking: record check failed for %s; skipping seed",
            series_id,
            exc_info=True,
        )
        return
    completed: list[str] = []
    pointer_episode_id: str | None = None
    pointer_order: tuple[float, ...] | None = None
    for raw in raw_items:
        episode_id = _text(raw.get("Id"))
        if not episode_id:
            continue
        user_data = raw.get("UserData")
        user_data = user_data if isinstance(user_data, Mapping) else {}
        played = bool(user_data.get("Played"))
        ticks = user_data.get("PlaybackPositionTicks")
        has_progress = played or (
            isinstance(ticks, (int, float))
            and not isinstance(ticks, bool)
            and ticks > 0
        )
        if played:
            completed.append(episode_id)
        if has_progress:
            order = _episode_order_from_raw(raw)
            if order is not None and (pointer_order is None or order > pointer_order):
                pointer_episode_id, pointer_order = episode_id, order
            elif order is None and pointer_order is None:
                # Unorderable episodes: the API order is chronological, so
                # keep the last-seen as the pointer.
                pointer_episode_id = episode_id
    try:
        await store.seed_record(
            user_id,
            series_id,
            completed_episode_ids=completed,
            pointer_episode_id=pointer_episode_id,
            pointer_order=pointer_order,
        )
    except Exception:
        _LOGGER.debug(
            "Series tracking: seed write failed for %s; continuing",
            series_id,
            exc_info=True,
        )


async def _async_execute_series_plan(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    plan: list[dict[str, Any]],
    *,
    series_id: str,
    media_player: str,
    operation: str,
    start_position_ticks: int | None,
    verb: str,
    context: Any = None,
) -> dict[str, Any]:
    """Shared queue/play tail for the series resume/restart flows.

    Mirrors the album resume tail (D3): prepare session, clear queue, add
    every remaining episode, play the first. ``start_position_ticks`` is
    ``None`` for resume (the saved Jellyfin position plays through) and ``0``
    for restart (BR1: a restarted cycle starts at 0:00).
    """
    session = await async_prepare_play_session(
        hass, runtime, media_player=media_player
    )
    if not session.get("success", False):
        return _base_result(
            success=False,
            status="repeat_reset_failed",
            operation=operation,
            intent="Series",
            query=None,
            message=(
                f"I could not reset the repeat settings for "
                f"{_state_friendly_name(hass, media_player)}."
            ),
            jellyfin_id=series_id,
            media_player=media_player,
            repeat_reset_response=session,
        )

    clear_response = await _action(
        hass,
        runtime,
        SERVICE_QUEUE_CLEAR,
        {"media_player": media_player},
        context=context,
    )
    if int(clear_response.get("status", 0) or 0) != 200:
        return _base_result(
            success=False,
            status="queue_clear_failed",
            operation=operation,
            intent="Series",
            query=None,
            message="I could not clear the media queue.",
            jellyfin_id=series_id,
            media_player=media_player,
            queue_response=clear_response,
        )

    last_queue_response: dict[str, Any] = clear_response
    for item in plan:
        queue_response = await _action(
            hass,
            runtime,
            SERVICE_QUEUE_ADD,
            {
                "media_player": media_player,
                "id": _text(item.get("id")),
                "name": _text(item.get("name")),
                "type": _text(item.get("type")),
                "artist": "",
                "album": "",
                "series": _text(item.get("series_name")) or "",
                "season": item.get("season") if item.get("season") is not None else "",
                "episode": (
                    item.get("episode") if item.get("episode") is not None else ""
                ),
            },
            context=context,
        )
        last_queue_response = queue_response
        if int(queue_response.get("status", 0) or 0) != 200:
            return _base_result(
                success=False,
                status="queue_add_failed",
                operation=operation,
                intent="Series",
                query=None,
                message=(
                    f"I could not add {_text(item.get('name')) or 'an episode'} "
                    f"to the media queue."
                ),
                jellyfin_id=item.get("id"),
                item=item,
                media_player=media_player,
                queue_response=queue_response,
            )

    first_item = plan[0]
    playback = await async_play_item(
        hass,
        runtime,
        item=first_item,
        media_player=media_player,
        start_position_ticks=start_position_ticks,
    )
    success = bool(playback.get("success", False))
    description = _clean_message(_pending_direct_description(first_item))
    message = (
        f"{verb}: playing {description} on {_state_friendly_name(hass, media_player)}."
        if success
        else (
            f"Queued {len(plan)} episode{'s' if len(plan) != 1 else ''}, "
            f"but playback failed."
        )
    )
    return _base_result(
        success=success,
        status="playing" if success else "playback_failed",
        operation=operation,
        intent="Series",
        query=None,
        message=message,
        jellyfin_id=first_item.get("id"),
        item=first_item,
        playback_plan=plan,
        media_player=media_player,
        queue_response=last_queue_response,
        playback_response=playback,
    )


async def async_resume_series(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    series_id: str,
    media_player: str,
    context: Any = None,
) -> dict[str, Any]:
    """Resume an incomplete series from its first unwatched episode (§2.3).

    Mirror of the album resume flow (D3): one-time UserData seed when no
    record exists (BR3), pointer-driven target selection, completed
    episodes removed from the queue, and the first remaining episode played
    with its saved Jellyfin position (no start-position override). The
    pointer is never advanced here — queueing and selection never move it
    (BR4); only the advancement hooks do. B2: the restart cycle survives
    resume -- the resumed episode is exempted from the cycle's 0:00
    forcing (its saved Jellyfin position is the cycle's actual progress)
    while the rest of the cycle keeps it.
    """
    # Not a playlist play/resume; clear the origin so the Q6 repeat-wrap
    # reset and the playlist completion hook do not touch the playlist store.
    runtime.queued_playlist_id = None
    # B2: the viewing cycle is independent of the player queue -- resume
    # never clears it wholesale. Ownership decides the per-episode
    # exemption below: the in-memory marker (same process) or the
    # persisted (user, player) cycle (the latter survives an HA restart,
    # when the in-memory marker and its owner are lost).
    owns_cycle = _owns_restart_cycle(runtime, media_player)
    store = runtime.series_tracking_store
    user_id = runtime.user_id
    if not owns_cycle and store is not None and user_id:
        owns_cycle = bool(store.restart_cycle_ids(user_id, media_player))

    raw_items, failure = await _async_fetch_series_episodes(
        hass, runtime, series_id, context=context
    )
    if failure is not None:
        message = (
            "The Jellyfin series episode list is incomplete; refusing to "
            "resume a partial series."
            if failure == "series_list_unavailable"
            else "I could not retrieve the series episodes from Jellyfin."
        )
        return _base_result(
            success=False,
            status=failure,
            operation="resume_series",
            intent="Series",
            query=None,
            message=message,
            jellyfin_id=series_id,
            media_player=media_player,
        )
    if not raw_items:
        return _base_result(
            success=False,
            status="series_empty",
            operation="resume_series",
            intent="Series",
            query=None,
            message="That series has no episodes in Jellyfin.",
            jellyfin_id=series_id,
            media_player=media_player,
        )

    await _async_seed_series_record(runtime, series_id, raw_items)

    completed_ids: frozenset[str] = frozenset()
    pointer_episode_id: str | None = None
    if store is not None and user_id:
        try:
            completed_ids = store.completed_ids(user_id, series_id)
            pointer_episode_id = store.pointer(user_id, series_id)
        except Exception:
            _LOGGER.debug(
                "Series tracking: state read failed for %s; resuming from episode 1",
                series_id,
                exc_info=True,
            )

    full_plan = [
        _series_episode_item(
            raw, series_name=_text(raw.get("SeriesName")) or "", series_id=series_id, default_season=1
        )
        for raw in raw_items
    ]
    target_index, target_status = _series_resume_target(
        full_plan, completed_ids, pointer_episode_id
    )
    if target_status != "target" or target_index is None:
        message = (
            "Every episode of this series is already complete."
            if target_status == "series_complete"
            else "This series has no unwatched episodes after the current resume point."
        )
        return _base_result(
            success=False,
            status=target_status,
            operation="resume_series",
            intent="Series",
            query=None,
            message=message,
            jellyfin_id=series_id,
            media_player=media_player,
            total_episodes=len(full_plan),
            completed_episodes=len(completed_ids),
        )

    plan = [
        item
        for item in full_plan[target_index:]
        if _text(item.get("id")) not in completed_ids
    ]
    if not plan:
        return _base_result(
            success=False,
            status="series_complete",
            operation="resume_series",
            intent="Series",
            query=None,
            message="Every episode of this series is already complete.",
            jellyfin_id=series_id,
            media_player=media_player,
            total_episodes=len(full_plan),
            completed_episodes=len(completed_ids),
        )

    # B2: exempt the resumed episode from the cycle's 0:00 forcing -- it
    # continues from its actual partial position (the saved Jellyfin
    # position IS the cycle's progress). Every other cycle episode keeps
    # the forcing, and the cycle itself survives the resume.
    if owns_cycle:
        target_id = _text(plan[0].get("id"))
        if target_id:
            _drop_restart_cycle_episode(runtime, media_player, target_id)
            await _async_drop_restart_cycle_episode_persisted(
                runtime, media_player, target_id
            )

    result = await _async_execute_series_plan(
        hass,
        runtime,
        plan,
        series_id=series_id,
        media_player=media_player,
        operation="resume_series",
        start_position_ticks=None,
        verb="Resuming series",
        context=context,
    )
    result["total_episodes"] = len(full_plan)
    result["completed_episodes"] = len(completed_ids)
    result["remaining_episodes"] = len(plan)
    return result


async def async_restart_series(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    series_id: str,
    media_player: str,
    context: Any = None,
) -> dict[str, Any]:
    """Restart a series from episode 1 at 0:00 (BR1/§2.4).

    Persists the initialized-but-empty record FIRST so the lazy seed can
    never reimport prior Jellyfin history, queues every episode (no
    completed filter), and plays the first at an explicit 0:00. The
    restart-cycle episode IDs are carried on the runtime so queue
    advancement also starts each cycle episode at 0:00. Jellyfin playback
    positions are never cleared destructively (BR1 — separate approval
    required); 0:00 is a play-time override only.
    """
    runtime.queued_playlist_id = None

    store = runtime.series_tracking_store
    user_id = runtime.user_id

    raw_items, failure = await _async_fetch_series_episodes(
        hass, runtime, series_id, context=context
    )
    if failure is not None:
        message = (
            "The Jellyfin series episode list is incomplete; refusing to "
            "restart a partial series."
            if failure == "series_list_unavailable"
            else "I could not retrieve the series episodes from Jellyfin."
        )
        return _base_result(
            success=False,
            status=failure,
            operation="restart_series",
            intent="Series",
            query=None,
            message=message,
            jellyfin_id=series_id,
            media_player=media_player,
        )
    if not raw_items:
        return _base_result(
            success=False,
            status="series_empty",
            operation="restart_series",
            intent="Series",
            query=None,
            message="That series has no episodes in Jellyfin.",
            jellyfin_id=series_id,
            media_player=media_player,
        )

    # B5: validate and construct the COMPLETE episode plan BEFORE the
    # reset -- malformed episode metadata must fail with a controlled
    # status and leave tracking + queue untouched (no reset before a
    # fully validated plan). The fetch already refuses unusable metadata;
    # this guard makes the ordering guarantee structural.
    try:
        full_plan = [
            _series_episode_item(
                raw, series_name=_text(raw.get("SeriesName")) or "", series_id=series_id, default_season=1
            )
            for raw in raw_items
        ]
    except (TypeError, ValueError):
        _LOGGER.debug(
            "Series tracking: restart plan construction failed for %s; "
            "malformed episode metadata",
            series_id,
            exc_info=True,
        )
        return _base_result(
            success=False,
            status="series_list_unavailable",
            operation="restart_series",
            intent="Series",
            query=None,
            message=(
                "The Jellyfin series episode list is incomplete; refusing to "
                "restart a partial series."
            ),
            jellyfin_id=series_id,
            media_player=media_player,
        )

    # BR1: persist the initialized-but-empty record before anything else can
    # seed from Jellyfin history. B5: a failed reset is a real failure --
    # the restart reports it instead of silently succeeding on stale
    # tracking state (no queue mutation happens after this point).
    if store is not None and user_id:
        try:
            await store.reset_series(user_id, series_id)
        except Exception:
            _LOGGER.debug(
                "Series tracking: restart reset failed for %s",
                series_id,
                exc_info=True,
            )
            return _base_result(
                success=False,
                status="tracking_reset_failed",
                operation="restart_series",
                intent="Series",
                query=None,
                message=(
                    "I could not reset the series tracking state, so I did "
                    "not restart the series."
                ),
                jellyfin_id=series_id,
                media_player=media_player,
            )

    # BR1: carry the cycle so queue advancement (which plays the next item
    # without an explicit start-ticks argument) also starts at 0:00. B2:
    # scope the in-memory marker to this player and persist it per
    # (user, player) so the cycle survives an HA restart.
    cycle_ids = frozenset(
        episode_id
        for episode_id in (_text(item.get("id")) for item in full_plan)
        if episode_id
    )
    runtime.restart_cycle_episode_ids = cycle_ids
    runtime.restart_cycle_media_player = media_player
    await _async_set_restart_cycle_persisted(runtime, media_player, cycle_ids)

    result = await _async_execute_series_plan(
        hass,
        runtime,
        full_plan,
        series_id=series_id,
        media_player=media_player,
        operation="restart_series",
        start_position_ticks=0,
        verb="Restarting series",
        context=context,
    )
    result["total_episodes"] = len(full_plan)
    result["remaining_episodes"] = len(full_plan)
    return result


async def async_play_playlist(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    playlist_id: str,
    media_player: str,
    context: Any = None,
) -> dict[str, Any]:
    """Play a full, ordered playlist queue and reset its tracking store (D3).

    Verbatim mirror of the album play tail: fetch the playlist's tracks via
    ``get_playlist_tracks`` (card 1), reset the playlist tracking store for
    this ``(user_id, playlist_id)`` (D3), build the full ordered queue, then
    play the first track at 0:00. The playlist queue origin is carried on the
    runtime as ``queued_playlist_id`` so the completion hook (card 2) marks
    playlist tracks complete; the album/native-queue path is unaffected.
    """

    playlist_store = runtime.playlist_tracking_store
    user_id = runtime.user_id

    # Fetch the full playlist track plan.
    response = await _action(
        hass,
        runtime,
        SERVICE_GET_PLAYLIST_TRACKS,
        {"playlist_id": playlist_id},
        context=context,
    )
    status = int(response.get("status", 0) or 0)
    playlist_items = _raw_items(response)
    if status != 200:
        return _base_result(
            success=False,
            status="playlist_lookup_failed",
            operation="play_playlist",
            intent="MusicPlaylist",
            query=None,
            message="I could not retrieve the playlist tracks from Jellyfin.",
            jellyfin_id=playlist_id,
            media_player=media_player,
            http_status=status,
        )
    if not playlist_items:
        return _base_result(
            success=False,
            status="playlist_empty",
            operation="play_playlist",
            intent="MusicPlaylist",
            query=None,
            message="That playlist has no playable tracks in Jellyfin.",
            jellyfin_id=playlist_id,
            media_player=media_player,
        )

    # Reset playlist tracking before building the full-track queue (D3).
    # Playing a playlist always starts from the beginning.
    playlist_name = _text(playlist_items[0].get("Name")) or "Playlist"
    if playlist_store is not None and user_id:
        try:
            await playlist_store.reset_playlist(user_id, playlist_id)
        except Exception:
            _LOGGER.debug(
                "Playlist tracking: reset_playlist failed for %s; continuing",
                playlist_id,
                exc_info=True,
            )

    plan = [_playlist_track_item(raw, playlist_name=playlist_name) for raw in playlist_items]

    # Enact the play tail: prepare session, clear queue, add all tracks,
    # play the first track at 0:00 (no start_position_ticks).
    session = await async_prepare_play_session(hass, runtime, media_player=media_player)
    if not session.get("success", False):
        return _base_result(
            success=False,
            status="repeat_reset_failed",
            operation="play_playlist",
            intent="MusicPlaylist",
            query=None,
            message=f"I could not reset the repeat settings for {_state_friendly_name(hass, media_player)}.",
            jellyfin_id=playlist_id,
            media_player=media_player,
            repeat_reset_response=session,
        )

    clear_response = await _action(
        hass,
        runtime,
        SERVICE_QUEUE_CLEAR,
        {"media_player": media_player},
        context=context,
    )
    if int(clear_response.get("status", 0) or 0) != 200:
        return _base_result(
            success=False,
            status="queue_clear_failed",
            operation="play_playlist",
            intent="MusicPlaylist",
            query=None,
            message="I could not clear the media queue.",
            jellyfin_id=playlist_id,
            media_player=media_player,
            queue_response=clear_response,
        )

    last_queue_response: dict[str, Any] = clear_response
    for item in plan:
        item_type = _text(item.get("type"))
        queue_response = await _action(
            hass,
            runtime,
            SERVICE_QUEUE_ADD,
            {
                "media_player": media_player,
                "id": _text(item.get("id")),
                "name": _text(item.get("name")),
                "type": item_type,
                "artist": _text(item.get("artist_name")) or _text(item.get("album_artist")),
                "album": _text(item.get("album")),
                "series": "",
                "season": "",
                "episode": "",
            },
            context=context,
        )
        last_queue_response = queue_response
        if int(queue_response.get("status", 0) or 0) != 200:
            return _base_result(
                success=False,
                status="queue_add_failed",
                operation="play_playlist",
                intent="MusicPlaylist",
                query=None,
                message=f"I could not add {_text(item.get('name')) or 'a track'} to the media queue.",
                jellyfin_id=item.get("id"),
                item=item,
                media_player=media_player,
                queue_response=queue_response,
            )

    first_item = plan[0]
    # Carry the playlist queue origin; the completion hook (card 2) marks
    # playlist tracks complete only while this is set.
    runtime.queued_playlist_id = playlist_id
    playback = await async_play_item(
        hass,
        runtime,
        item=first_item,
        media_player=media_player,
    )
    success = bool(playback.get("success", False))
    description = _clean_message(_pending_direct_description(first_item))
    message = (
        f"Playing playlist: {description} on {_state_friendly_name(hass, media_player)}."
        if success
        else f"Queued {len(plan)} track{'s' if len(plan) != 1 else ''}, but playback failed."
    )
    return _base_result(
        success=success,
        status="playing" if success else "playback_failed",
        operation="play_playlist",
        intent="MusicPlaylist",
        query=None,
        message=message,
        jellyfin_id=first_item.get("id"),
        item=first_item,
        playback_plan=plan,
        media_player=media_player,
        total_tracks=len(plan),
        queue_response=last_queue_response,
        playback_response=playback,
    )


async def async_resume_playlist(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    playlist_id: str,
    media_player: str,
    context: Any = None,
) -> dict[str, Any]:
    """Resume a partially completed playlist from the first unplayed track.

    Verbatim mirror of :func:`async_resume_album`: fetch the full playlist
    track plan, drop the tracks already recorded as complete in the playlist
    tracking store, then play the first remaining track at 0:00 — a filtered
    queue, not a seek. The store is intentionally NOT reset here: resuming
    must preserve the completed tracks, not clear them.
    """

    playlist_store = runtime.playlist_tracking_store
    user_id = runtime.user_id

    # Fetch the full playlist track plan.
    response = await _action(
        hass,
        runtime,
        SERVICE_GET_PLAYLIST_TRACKS,
        {"playlist_id": playlist_id},
        context=context,
    )
    status = int(response.get("status", 0) or 0)
    playlist_items = _raw_items(response)
    if status != 200:
        return _base_result(
            success=False,
            status="playlist_lookup_failed",
            operation="resume_playlist",
            intent="MusicPlaylist",
            query=None,
            message="I could not retrieve the playlist tracks from Jellyfin.",
            jellyfin_id=playlist_id,
            media_player=media_player,
            http_status=status,
        )
    if not playlist_items:
        return _base_result(
            success=False,
            status="playlist_empty",
            operation="resume_playlist",
            intent="MusicPlaylist",
            query=None,
            message="That playlist has no playable tracks in Jellyfin.",
            jellyfin_id=playlist_id,
            media_player=media_player,
        )

    # Determine completed track IDs from the playlist tracking store.
    completed_ids: frozenset[str] = frozenset()
    if playlist_store is not None and user_id:
        try:
            completed_ids = playlist_store.completed_ids(user_id, playlist_id)
        except Exception:
            _LOGGER.debug(
                "Playlist tracking: completed_ids failed for %s; continuing",
                playlist_id,
                exc_info=True,
            )

    # Build the full plan, then filter out already-completed tracks.
    playlist_name = _text(playlist_items[0].get("Name")) or "Playlist"
    full_plan = [_playlist_track_item(raw, playlist_name=playlist_name) for raw in playlist_items]
    plan = [
        item for item in full_plan
        if _text(item.get("id")) not in completed_ids
    ]

    if not plan:
        return _base_result(
            success=False,
            status="playlist_complete",
            operation="resume_playlist",
            intent="MusicPlaylist",
            query=None,
            message="All tracks in this playlist are already complete.",
            jellyfin_id=playlist_id,
            media_player=media_player,
            total_tracks=len(full_plan),
            completed_tracks=len(completed_ids),
        )

    # Enact the play tail: prepare session, clear queue, add remaining tracks,
    # play the first remaining track at 0:00 (no start_position_ticks).
    session = await async_prepare_play_session(hass, runtime, media_player=media_player)
    if not session.get("success", False):
        return _base_result(
            success=False,
            status="repeat_reset_failed",
            operation="resume_playlist",
            intent="MusicPlaylist",
            query=None,
            message=f"I could not reset the repeat settings for {_state_friendly_name(hass, media_player)}.",
            jellyfin_id=playlist_id,
            media_player=media_player,
            repeat_reset_response=session,
        )

    clear_response = await _action(
        hass,
        runtime,
        SERVICE_QUEUE_CLEAR,
        {"media_player": media_player},
        context=context,
    )
    if int(clear_response.get("status", 0) or 0) != 200:
        return _base_result(
            success=False,
            status="queue_clear_failed",
            operation="resume_playlist",
            intent="MusicPlaylist",
            query=None,
            message="I could not clear the media queue.",
            jellyfin_id=playlist_id,
            media_player=media_player,
            queue_response=clear_response,
        )

    last_queue_response: dict[str, Any] = clear_response
    for item in plan:
        item_type = _text(item.get("type"))
        queue_response = await _action(
            hass,
            runtime,
            SERVICE_QUEUE_ADD,
            {
                "media_player": media_player,
                "id": _text(item.get("id")),
                "name": _text(item.get("name")),
                "type": item_type,
                "artist": _text(item.get("artist_name")) or _text(item.get("album_artist")),
                "album": _text(item.get("album")),
                "series": "",
                "season": "",
                "episode": "",
            },
            context=context,
        )
        last_queue_response = queue_response
        if int(queue_response.get("status", 0) or 0) != 200:
            return _base_result(
                success=False,
                status="queue_add_failed",
                operation="resume_playlist",
                intent="MusicPlaylist",
                query=None,
                message=f"I could not add {_text(item.get('name')) or 'a track'} to the media queue.",
                jellyfin_id=item.get("id"),
                item=item,
                media_player=media_player,
                queue_response=queue_response,
            )

    first_item = plan[0]
    # Carry the playlist queue origin; the completion hook (card 2) marks
    # playlist tracks complete only while this is set.
    runtime.queued_playlist_id = playlist_id
    playback = await async_play_item(
        hass,
        runtime,
        item=first_item,
        media_player=media_player,
    )
    success = bool(playback.get("success", False))
    description = _clean_message(_pending_direct_description(first_item))
    message = (
        f"Resuming playlist: playing {description} on {_state_friendly_name(hass, media_player)}."
        if success
        else f"Queued {len(plan)} remaining track{'s' if len(plan) != 1 else ''}, but playback failed."
    )
    return _base_result(
        success=success,
        status="playing" if success else "playback_failed",
        operation="resume_playlist",
        intent="MusicPlaylist",
        query=None,
        message=message,
        jellyfin_id=first_item.get("id"),
        item=first_item,
        playback_plan=plan,
        media_player=media_player,
        total_tracks=len(full_plan),
        completed_tracks=len(completed_ids),
        remaining_tracks=len(plan),
        queue_response=last_queue_response,
        playback_response=playback,
    )


async def async_append_playlist(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    playlist_id: str,
    media_player: str,
    context: Any = None,
) -> dict[str, Any]:
    """Append every track of a playlist to the existing queue without playing.

    Fetches the playlist's ordered track plan via ``get_playlist_tracks``,
    then adds each track to the media queue via ``queue_add``. Unlike
    :func:`async_play_playlist`, this does NOT clear the queue and does NOT
    play the first track — it appends onto the existing queue. It DOES
    reset the playlist tracking store for this ``(user_id, playlist_id)``
    (D3, mirroring ``async_play_playlist``) and DOES set the playlist queue
    origin (``queued_playlist_id``) so the completion hook (card 2) marks
    this playlist's tracks complete when they are later played from the
    queue.
    """

    playlist_store = runtime.playlist_tracking_store
    user_id = runtime.user_id

    # Fetch the full playlist track plan.
    response = await _action(
        hass,
        runtime,
        SERVICE_GET_PLAYLIST_TRACKS,
        {"playlist_id": playlist_id},
        context=context,
    )
    status = int(response.get("status", 0) or 0)
    playlist_items = _raw_items(response)
    if status != 200:
        return _base_result(
            success=False,
            status="playlist_lookup_failed",
            operation="append_playlist",
            intent="MusicPlaylist",
            query=None,
            message="I could not retrieve the playlist tracks from Jellyfin.",
            jellyfin_id=playlist_id,
            media_player=media_player,
            http_status=status,
        )
    if not playlist_items:
        return _base_result(
            success=False,
            status="playlist_empty",
            operation="append_playlist",
            intent="MusicPlaylist",
            query=None,
            message="That playlist has no playable tracks in Jellyfin.",
            jellyfin_id=playlist_id,
            media_player=media_player,
        )

    # Reset playlist tracking before building the full-track queue (D3).
    # Adding a playlist plays it from the beginning, like album-add.
    playlist_name = _text(playlist_items[0].get("Name")) or "Playlist"
    if playlist_store is not None and user_id:
        try:
            await playlist_store.reset_playlist(user_id, playlist_id)
        except Exception:
            _LOGGER.debug(
                "Playlist tracking: reset_playlist failed for %s; continuing",
                playlist_id,
                exc_info=True,
            )

    plan = [_playlist_track_item(raw, playlist_name=playlist_name) for raw in playlist_items]

    # Append every track to the existing queue (no clearing, no playback).
    last_queue_response: dict[str, Any] = {}
    for item in plan:
        item_type = _text(item.get("type"))
        queue_response = await _action(
            hass,
            runtime,
            SERVICE_QUEUE_ADD,
            {
                "media_player": media_player,
                "id": _text(item.get("id")),
                "name": _text(item.get("name")),
                "type": item_type,
                "artist": _text(item.get("artist_name")) or _text(item.get("album_artist")),
                "album": _text(item.get("album")),
                "series": "",
                "season": "",
                "episode": "",
            },
            context=context,
        )
        last_queue_response = queue_response
        if int(queue_response.get("status", 0) or 0) != 200:
            return _base_result(
                success=False,
                status="queue_add_failed",
                operation="append_playlist",
                intent="MusicPlaylist",
                query=None,
                message=f"I could not add {_text(item.get('name')) or 'a track'} to the media queue.",
                jellyfin_id=item.get("id"),
                item=item,
                media_player=media_player,
                queue_response=queue_response,
            )

    description = _clean_message(_pending_direct_description(plan[0]))
    message = (
        f"Added playlist to the queue: {description} — "
        f"{len(plan)} track{'s' if len(plan) != 1 else ''} queued."
    )
    # Carry the playlist queue origin; the completion hook (card 2) marks
    # playlist tracks complete only while this is set.
    runtime.queued_playlist_id = playlist_id
    return _base_result(
        success=True,
        status="added_to_queue",
        operation="append_playlist",
        intent="MusicPlaylist",
        query=None,
        message=message,
        jellyfin_id=plan[0].get("id"),
        item=plan[0],
        playback_plan=plan,
        media_player=media_player,
        total_tracks=len(plan),
        queue_response=last_queue_response,
    )


__all__ = [
    "async_append_playlist",
    "async_media_orchestrator",
    "async_play_pending_media",
    "async_play_playlist",
    "async_resolve_episode_title",
    "async_resolve_media_intent",
    "async_resolve_tv_episode",
    "async_resume_album",
    "async_resume_pending_media_request",
    "async_resume_playlist",
    "normalize_jellyfin_item",
]
