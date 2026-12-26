"""High-level media actions formerly implemented as Home Assistant scripts."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .configuration import require_playback_target
from .item_lookup import async_get_native_item
from .playback import PlaybackTargetUnavailableError, async_play_on_chromecast
from .queue_store import QueueStoreError
from .runtime import JellyfinAssistRuntime


def _text(value: Any) -> str:
    return "" if value in (None, "") else str(value).strip()


def _player_name(hass: Any, media_player: str) -> str:
    state = hass.states.get(media_player) if getattr(hass, "states", None) else None
    attrs = getattr(state, "attributes", {}) or {}
    return _text(attrs.get("friendly_name")) or media_player


def _body(response: Mapping[str, Any]) -> dict[str, Any]:
    content = response.get("content")
    return dict(content) if isinstance(content, Mapping) else {}


def _restart_cycle_zero_override(
    runtime: JellyfinAssistRuntime, item_id: str
) -> int | None:
    """B2: 0 for a restart-cycle episode WITHOUT new-cycle progress evidence.

    The cycle is per ``(user, series)``, independent of the player queue,
    so every player plays cycle episodes under the same rule. Evidence of
    genuine new-cycle progress is the tracking store's completed set and
    resume pointer for ``(user, series)``: a restart resets both, and only
    real playback writes them (BR4), so an episode in either has a saved
    Jellyfin position that IS the cycle's progress and keeps it. Every
    other cycle episode is forced to 0:00 -- stale pre-cycle positions
    must never leak into the new cycle. The persisted cycle is the source
    of truth (it survives an HA restart); the in-memory marker is the
    same-process fallback (e.g. when the best-effort persist failed).
    """
    if not item_id:
        return None
    store = runtime.series_tracking_store
    user_id = runtime.user_id
    cycle_series: str | None = None
    if store is not None and user_id:
        cycle_series = store.find_restart_cycle_series(user_id, item_id)
    if cycle_series is None:
        if item_id not in getattr(runtime, "restart_cycle_episode_ids", frozenset()):
            return None
        cycle_series = getattr(runtime, "restart_cycle_series_id", None)
    if cycle_series is None:
        # In the cycle but no series to check evidence against: force.
        return 0
    if store is not None and user_id:
        if item_id in store.completed_ids(user_id, cycle_series):
            return None
        if store.pointer(user_id, cycle_series) == item_id:
            return None
    return 0


async def _queue_call(runtime: JellyfinAssistRuntime, operation: str, **kwargs: Any) -> dict[str, Any]:
    try:
        require_playback_target(runtime.playback_targets, str(kwargs.get("player") or ""))
    except ValueError as err:
        return {
            "status": 403,
            "content": {"success": False, "status": "invalid_playback_target", "message": str(err)},
            "headers": {},
        }
    client = runtime.queue_client
    if client is None:
        return {
            "status": 503,
            "content": {
                "success": False,
                "status": "unavailable",
                "message": "Queue service is not configured.",
            },
            "headers": {},
        }
    try:
        return await getattr(client, f"async_{operation}")(**kwargs)
    except (QueueStoreError, ValueError) as err:
        return {
            "status": 503,
            "content": {
                "success": False,
                "status": "unavailable",
                "message": str(err),
            },
            "headers": {},
        }


async def async_play_item(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    item: Mapping[str, Any],
    media_player: str,
    start_position_ticks: int | None = None,
) -> dict[str, Any]:
    """Play one resolved Jellyfin item.

    A single media_player.play_media call wakes an idle Chromecast and
    launches the default media receiver with the actual video URL, so no
    pre-step turn_on is required. (A prior turn_on cast the HA branded
    splash image, leaving a blue background around letterboxed video.)
    """

    try:
        require_playback_target(runtime.playback_targets, media_player)
    except ValueError as err:
        return {
            "success": False,
            "status": "invalid_playback_target",
            "message": str(err),
            "media_player": media_player,
        }

    item_id = _text(item.get("id"))
    title = _text(item.get("name"))
    media_type = _text(item.get("type"))
    year = item.get("year")
    if not item_id:
        return {
            "success": False,
            "status": "invalid_item",
            "message": "The media item does not contain a Jellyfin ID.",
            "item": dict(item),
            "media_player": media_player,
        }
    if not title:
        return {
            "success": False,
            "status": "invalid_item",
            "message": "The media item does not contain a name.",
            "item": dict(item),
            "media_player": media_player,
        }

    # No explicit turn_on: HA's Cast integration play_media wakes an idle
    # Cast and launches the default media receiver directly. The former
    # turn_on call cast CAST_SPLASH (the HA branded image), producing a
    # blue branded background around letterboxed videos.

    # BR1/§2.4: episodes inside an active restart cycle start at 0:00
    # unless the new cycle has genuine progress recorded for them. Queue
    # advancement plays the next item without an explicit
    # ``start_position_ticks`` and ``async_prepare_playback_item`` refetches
    # UserData, so without this forcing a restarted episode would seek back
    # to a stale Jellyfin position. An explicit ticks argument always wins.
    if start_position_ticks is None:
        start_position_ticks = _restart_cycle_zero_override(runtime, item_id)

    try:
        playback = await async_play_on_chromecast(
            hass,
            runtime,
            target_entity_id=media_player,
            item_id=item_id,
            start_position_ticks=start_position_ticks,
        )
    except PlaybackTargetUnavailableError as err:
        # Review correction: surface the reason (player + unavailable) in the
        # user-facing response instead of hiding it behind the generic
        # playback_failed message; speak/display follow the success contract.
        player_name = _player_name(hass, media_player)
        message = (
            f"I found {title}, but {player_name} is unavailable, "
            "so playback failed."
        )
        return {
            "success": False,
            "status": "playback_target_unavailable",
            "message": message,
            "speak": message,
            "display": message,
            "item": dict(item),
            "media_player": media_player,
            "error": str(err),
        }
    except Exception as err:
        return {
            "success": False,
            "status": "playback_failed",
            "message": f"I found {title}, but playback failed.",
            "item": dict(item),
            "media_player": media_player,
            "error": str(err),
        }

    player_name = _player_name(hass, media_player)
    year_text = f" ({year})" if year not in (None, "") else ""
    message = f"Playing {title}{year_text} on {player_name}."
    return {
        "success": True,
        "status": "playing",
        "message": message,
        "speak": message,
        "display": message,
        "item_id": item_id,
        "item_name": title,
        "item_type": media_type,
        "item_year": year,
        "media_player": media_player,
        "playback_response": playback,
    }


async def async_prepare_play_session(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    media_player: str,
) -> dict[str, Any]:
    """Reset repeat state before a new play request replaces a queue."""

    try:
        require_playback_target(runtime.playback_targets, media_player)
    except ValueError as err:
        return {
            "success": False,
            "status": "invalid_playback_target",
            "message": str(err),
            "media_player": media_player,
        }

    player_name = _player_name(hass, media_player)
    response = await _queue_call(
        runtime,
        "settings",
        player=media_player,
        repeat_item=False,
        repeat_queue=False,
    )
    body = _body(response)
    success = (
        int(response.get("status", 0) or 0) == 200
        and bool(body.get("success", False))
        and not bool(body.get("repeat_item", False))
        and not bool(body.get("repeat_queue", False))
    )
    if not success:
        message = f"I could not reset the repeat settings for {player_name}."
        return {
            "success": False,
            "status": "repeat_reset_failed",
            "operation": "play",
            "intent": None,
            "query": None,
            "message": message,
            "speak": message,
            "display": message,
            "media_player": media_player,
            "repeat_item": bool(body.get("repeat_item", False)),
            "repeat_queue": bool(body.get("repeat_queue", False)),
            "queue_response": response,
        }
    message = f"Repeat settings reset for {player_name}."
    return {
        "success": True,
        "status": "ready",
        "operation": "play",
        "intent": None,
        "query": None,
        "message": message,
        "speak": message,
        "display": message,
        "media_player": media_player,
        "repeat_item": False,
        "repeat_queue": False,
        "queue_response": response,
    }


def _episode_number(item: Mapping[str, Any], raw: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        value = item.get(key)
        if value not in (None, ""):
            return value
    for key in keys:
        # Raw Jellyfin keys differ from normalized script keys.
        raw_key = {"season_number": "ParentIndexNumber", "parent_index_number": "ParentIndexNumber", "season": "ParentIndexNumber", "episode_number": "IndexNumber", "index_number": "IndexNumber", "episode": "IndexNumber"}.get(key)
        if raw_key and raw.get(raw_key) not in (None, ""):
            return raw.get(raw_key)
    return ""


async def async_queue_insert_next_item(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    item: Mapping[str, Any],
    media_player: str,
) -> dict[str, Any]:
    """Insert a single item at the next-to-play position in the queue.

    Deliberately distinct from :func:`async_queue_add_item`: it calls the
    native ``insert_next`` operation on the queue store, which inserts at
    ``current_index + 1`` (or index 0 when nothing is playing).  It does
    NOT start playback, clear the queue, reset repeat settings, or alter
    playlist-tracking state.
    """
    try:
        require_playback_target(runtime.playback_targets, media_player)
    except ValueError as err:
        return {
            "success": False,
            "status": "invalid_playback_target",
            "message": str(err),
            "media_player": media_player,
        }
    normalized = dict(item)
    item_id = _text(normalized.get("id"))
    title = _text(normalized.get("name"))
    media_type = _text(normalized.get("type"))
    year = normalized.get("year", "")
    player_name = _player_name(hass, media_player)
    if not item_id:
        return {
            "success": False,
            "status": "invalid_item",
            "message": "The media item does not contain a Jellyfin ID.",
            "speak": "I couldn't insert that media because it does not have a valid Jellyfin ID.",
            "display": "I couldn't insert that media because it does not have a valid Jellyfin ID.",
            "item": normalized,
            "media_player": media_player,
        }
    if not title:
        return {
            "success": False,
            "status": "invalid_item",
            "message": "The media item does not contain a name.",
            "speak": "I couldn't insert that media because its name is missing.",
            "display": "I couldn't insert that media because its name is missing.",
            "item": normalized,
            "media_player": media_player,
        }
    artist = (
        _text(normalized.get("artist_name"))
        or _text(normalized.get("album_artist"))
        or _text(normalized.get("artist"))
    )
    album = _text(normalized.get("album"))
    series = (
        _text(normalized.get("series_name"))
        or _text(normalized.get("series"))
    )
    if media_type == "Audio":
        season = episode = ""
    else:
        season = normalized.get("season", "")
        episode = normalized.get("episode", "")
    insert_result = await _queue_call(
        runtime,
        "insert_next",
        player=media_player,
        item={
            "id": item_id,
            "name": title,
            "type": media_type,
            "artist": artist,
            "album": album,
            "series": series,
            "season": season,
            "episode": episode,
        },
    )
    insert_body = _body(insert_result)
    insert_status = int(insert_result.get("status", 0) or 0)
    if insert_status != 200 or not bool(insert_body.get("success", False)):
        message = f"I found {title}, but I couldn't insert it next in the queue for {player_name}."
        spoken = f"I found {title}, but I couldn't insert it next in the queue for {player_name}."
        return {
            "success": False,
            "status": "insert_failed",
            "message": message,
            "speak": spoken,
            "display": spoken,
            "item": normalized,
            "media_player": media_player,
            "queue_http_status": insert_status,
            "queue_response": insert_body,
        }
    display_title = f"{title} ({year})" if year not in (None, "") else title
    spoken_title = f"{title} from {year}" if year not in (None, "") else title
    message = f"Inserted {display_title} next in the queue for {player_name}."
    return {
        "success": True,
        "status": "inserted",
        "message": message,
        "speak": f"Inserted {spoken_title} next in the queue for {player_name}.",
        "display": f"Inserted {display_title} next in the queue for {player_name}.",
        "item": normalized,
        "item_id": item_id,
        "item_name": title,
        "item_type": media_type,
        "item_year": year,
        "media_player": media_player,
        "queue_http_status": insert_status,
        "queue_insert_status": _text(insert_body.get("status")),
        "queue_after_count": int(insert_body.get("count", 0) or 0),
        "queue_after_next": (insert_body.get("next") or {}).get("name", "") if isinstance(insert_body.get("next"), Mapping) else "",
    }


async def async_queue_add_item(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    *,
    item: Mapping[str, Any],
    media_player: str,
) -> dict[str, Any]:
    """Add one resolved item while preserving the historical script contract."""

    try:
        require_playback_target(runtime.playback_targets, media_player)
    except ValueError as err:
        return {
            "success": False,
            "status": "invalid_playback_target",
            "message": str(err),
            "media_player": media_player,
        }

    normalized = dict(item)
    item_id = _text(normalized.get("id"))
    title = _text(normalized.get("name"))
    media_type = _text(normalized.get("type"))
    year = normalized.get("year", "")
    player_name = _player_name(hass, media_player)
    if not item_id:
        return {
            "success": False,
            "status": "invalid_item",
            "message": "The media item does not contain a Jellyfin ID.",
            "speak": "I couldn't add that media because it does not have a valid Jellyfin ID.",
            "display": "I couldn't add that media because it does not have a valid Jellyfin ID.",
            "item": normalized,
            "media_player": media_player,
        }
    if not title:
        return {
            "success": False,
            "status": "invalid_item",
            "message": "The media item does not contain a name.",
            "speak": "I couldn't add that media because its name is missing.",
            "display": "I couldn't add that media because its name is missing.",
            "item": normalized,
            "media_player": media_player,
        }

    raw: dict[str, Any] = {}
    if media_type == "Episode":
        try:
            raw = await async_get_native_item(runtime, item_id)
        except Exception:
            raw = {}

    artist = (
        _text(normalized.get("artist_name"))
        or _text(normalized.get("album_artist"))
        or _text(normalized.get("artist"))
    )
    album = _text(normalized.get("album"))
    series = (
        _text(normalized.get("series_name"))
        or _text(normalized.get("series"))
        or _text(raw.get("SeriesName"))
    )
    if media_type == "Episode":
        season = _episode_number(normalized, raw, "season_number", "parent_index_number", "season")
        episode = _episode_number(normalized, raw, "episode_number", "index_number", "episode")
    elif media_type == "Audio":
        season = episode = ""
    else:
        season = normalized.get("season", "")
        episode = normalized.get("episode", "")

    before = await _queue_call(runtime, "get", player=media_player)
    before_body = _body(before)
    add = await _queue_call(
        runtime,
        "add",
        player=media_player,
        item={
            "id": item_id,
            "name": title,
            "type": media_type,
            "artist": artist,
            "album": album,
            "series": series,
            "season": season,
            "episode": episode,
        },
    )
    add_body = _body(add)
    add_status = int(add.get("status", 0) or 0)
    if add_status != 200 or not bool(add_body.get("success", False)):
        message = f"I found {title}, but I couldn't add it to the Jellyfin Assist queue for {player_name}."
        spoken = f"I found {title}, but I couldn't add it to the queue for {player_name}."
        return {
            "success": False,
            "status": "add_failed",
            "message": message,
            "speak": spoken,
            "display": spoken,
            "item": normalized,
            "media_player": media_player,
            "queue_http_status": add_status,
            "queue_response": add_body,
        }

    display_title = f"{title} ({year})" if year not in (None, "") else title
    spoken_title = f"{title} from {year}" if year not in (None, "") else title
    message = f"Added {display_title} to the Jellyfin Assist queue for {player_name}."
    return {
        "success": True,
        "status": "added",
        "message": message,
        "speak": f"Added {spoken_title} to the queue for {player_name}.",
        "display": f"Added {display_title} to the queue for {player_name}.",
        "item": normalized,
        "item_id": item_id,
        "item_name": title,
        "item_type": media_type,
        "item_year": year,
        "media_player": media_player,
        "queue_before_count": int(before_body.get("count", 0) or 0),
        "queue_before_current": (before_body.get("current") or {}).get("name", "") if isinstance(before_body.get("current"), Mapping) else "",
        "queue_add_http_status": add_status,
        "queue_add_status": _text(add_body.get("status")),
        "queue_after_count": int(add_body.get("count", 0) or 0),
        "queue_after_current": (add_body.get("current") or {}).get("name", "") if isinstance(add_body.get("current"), Mapping) else "",
    }


__all__ = [
    "async_play_item",
    "async_prepare_play_session",
    "async_queue_add_item",
    "async_queue_insert_next_item",
]
