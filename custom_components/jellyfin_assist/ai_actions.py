"""HA-dependent action layer for the JMA AI tools (Card 2).

``ai_tools.py`` stays Home Assistant-independent (pure argument coercion and
payload builders). This module holds everything that touches Home Assistant,
the Jellyfin Assist runtime, the catalog index, and the playback/queue
machinery:

* ``jma.play`` (AC2/AC3/AC4/AC9/AC11): resolve the media player through the
  existing ``resolve_media_player`` service FIRST (D11), validate every
  proposed catalog ID in two stages (D7: CatalogIndex membership, then a
  native re-query) BEFORE any queue mutation, then execute the playback
  through the shared ``_async_execute_playback_plan`` tail. Shortfalls are
  reported, never fabricated (D8).
* ``jma.queue`` (AC5): status/shuffle/repeat/clear through the existing
  ``queue_control`` entry points after the same D11 resolution; a missing
  queue client is reported as a 503 ``unavailable`` outcome.

Every entry point is total: coercion errors, resolution failures, stale
items, and backend exceptions all come back as JSON payloads, never raised
into the conversation loop. Model independence: no agent, model, or backend
identity is referenced.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .ai_tools import (
    build_play_payload,
    build_queue_payload,
    coerce_play_args,
    coerce_queue_args,
)
from .const import (
    ATTR_CONFIG_ENTRY_ID,
    ATTR_MEDIA_PLAYER,
    ATTR_MEDIA_PLAYER_NAME,
    DOMAIN,
    SERVICE_RESOLVE_MEDIA_PLAYER,
)
from .item_lookup import async_get_native_item
from .orchestration import _async_execute_playback_plan, normalize_jellyfin_item
from .queue_control import (
    async_clear_queue,
    async_queue_status,
    async_repeat_set,
    async_shuffle_queue,
    async_whats_playing,
)
from .runtime import JellyfinAssistRuntime
from .search.genre_normalizer import normalize_genre_name

__all__ = ["async_jma_play", "async_jma_queue"]


def _text(value: Any) -> str:
    """Coerce a value to a stripped string (empty string for None)."""
    if value is None:
        return ""
    return str(value).strip()


async def _resolve_player(
    hass: Any, runtime: JellyfinAssistRuntime, player_text: str
) -> dict[str, Any]:
    """Resolve the playback target through the existing D11 service path.

    This calls the integration's ``resolve_media_player`` service so the
    resolution behaves exactly like the voice path (D11/D4): configured
    default fallback, ambiguity reporting with candidates, and fuzzy
    matching against the configured playback targets.

    Returns a mapping with ``resolved``, ``entity_id``, ``name``,
    ``ambiguous``, ``candidates`` and ``error`` keys.
    """
    data: dict[str, Any] = {
        ATTR_CONFIG_ENTRY_ID: _text(getattr(runtime, "entry_id", "")),
    }
    if player_text:
        data[ATTR_MEDIA_PLAYER] = player_text
    response = await hass.services.async_call(
        DOMAIN,
        SERVICE_RESOLVE_MEDIA_PLAYER,
        data,
        blocking=True,
        return_response=True,
    )
    if not isinstance(response, Mapping):
        response = {}
    if bool(response.get("success", False)):
        entity_id = _text(response.get(ATTR_MEDIA_PLAYER))
        if entity_id:
            return {
                "resolved": True,
                "entity_id": entity_id,
                "name": _text(response.get(ATTR_MEDIA_PLAYER_NAME)),
                "ambiguous": False,
                "candidates": [],
                "error": "",
            }
    diagnostics = response.get("player_resolution")
    candidates: list[Any] = []
    if isinstance(diagnostics, Mapping):
        raw_candidates = diagnostics.get("candidates")
        if isinstance(raw_candidates, list):
            candidates = list(raw_candidates)
    reason = _text(response.get("reason"))
    ambiguous = reason == "explicit_player_ambiguous"
    if ambiguous:
        error = "The requested media player is ambiguous; pick one of the candidates."
    else:
        error = f"The media player could not be resolved ({reason or 'unknown reason'})."
    return {
        "resolved": False,
        "entity_id": "",
        "name": "",
        "ambiguous": ambiguous,
        "candidates": candidates if ambiguous else [],
        "error": error,
    }


def _catalog_membership(
    runtime: JellyfinAssistRuntime, item_ids: Sequence[str]
) -> tuple[list[str], list[str]]:
    """D7 stage 1: split IDs into catalog-known and missing (order kept)."""
    index = getattr(getattr(runtime, "catalog_manager", None), "index", None)
    valid_ids: list[str] = []
    missing_ids: list[str] = []
    for item_id in item_ids:
        record = index.get(item_id) if index is not None else None
        if record is not None:
            valid_ids.append(item_id)
        else:
            missing_ids.append(item_id)
    return valid_ids, missing_ids


async def _requery_native(
    runtime: JellyfinAssistRuntime, item_ids: Sequence[str]
) -> tuple[list[dict[str, Any]], list[str]]:
    """D7 stage 2: re-query the native client; failures are stale IDs.

    A stale ID is a catalog-cache entry whose item no longer exists on the
    server. Any client error (including a missing item) marks the ID stale;
    nothing is fabricated.
    """
    natives: list[dict[str, Any]] = []
    stale_ids: list[str] = []
    for item_id in item_ids:
        try:
            native = await async_get_native_item(runtime, item_id)
        except Exception:  # noqa: BLE001 - stale/unreachable items are data.
            native = None
        if isinstance(native, Mapping):
            natives.append(dict(native))
        else:
            stale_ids.append(item_id)
    return natives, stale_ids


async def _execute_plan(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    playback_plan: list[dict[str, Any]],
    args: Mapping[str, Any],
    *,
    media_player: str,
    media_player_name: str,
    requested: int,
    similarity: str | None = None,
) -> dict[str, Any]:
    """Run a validated playback plan through the shared orchestration tail.

    ``mode="queue"`` adds the items without starting playback; the default
    ``mode="play"`` clears, queues and starts with the first item, exactly
    like the existing playback paths (D4: reuse, never reimplement).
    """
    mode = _text(args.get("mode")).casefold() or "play"
    operation = "add" if mode == "queue" else "play"
    resolver: dict[str, Any] = {
        "intent": "ai_tool",
        "query": "",
        "item": playback_plan[0],
        "items": list(playback_plan),
        "season": None,
    }
    plan_result = await _async_execute_playback_plan(
        hass,
        runtime,
        resolver,
        playback_plan,
        operation=operation,
        media_player=media_player,
        media_player_name=media_player_name,
    )
    if not isinstance(plan_result, Mapping):
        plan_result = {}
    success = bool(plan_result.get("success", False))
    status = _text(plan_result.get("status")) or (
        "added" if operation == "add" else "playing"
    )
    message = _text(plan_result.get("message"))
    return build_play_payload(
        valid=True,
        play=success and operation == "play",
        status=status,
        requested=requested,
        actual=len(playback_plan),
        message=message,
        items=[dict(item) for item in playback_plan],
        media_player=media_player,
        media_player_name=media_player_name,
        similarity=similarity,
        error="" if success else (message or "Playback could not be completed."),
    )


async def _play_item_ids(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    args: Mapping[str, Any],
    *,
    media_player: str,
    media_player_name: str,
) -> dict[str, Any]:
    """Validate and play/queue an explicit list of catalog IDs (AC2/AC3)."""
    item_ids = list(args.get("item_ids") or [])
    requested = args.get("requested_count")
    if not isinstance(requested, int) or requested < 1:
        requested = len(item_ids) or 1

    # D7 stage 1: CatalogIndex membership. Any unknown ID is all-or-nothing:
    # report and stop before touching the queue or the native client.
    valid_ids, missing_ids = _catalog_membership(runtime, item_ids)
    if missing_ids:
        return build_play_payload(
            valid=False,
            play=False,
            status="invalid_ids",
            requested=requested,
            actual=0,
            media_player=media_player,
            media_player_name=media_player_name,
            missing_ids=missing_ids,
            error=f"Unknown catalog IDs: {', '.join(missing_ids)}.",
        )

    # D7 stage 2: native re-query. Stale IDs stop the call the same way.
    natives, stale_ids = await _requery_native(runtime, valid_ids)
    if stale_ids:
        return build_play_payload(
            valid=False,
            play=False,
            status="invalid_ids",
            requested=requested,
            actual=0,
            media_player=media_player,
            media_player_name=media_player_name,
            stale_ids=stale_ids,
            error=f"Items no longer on the server: {', '.join(stale_ids)}.",
        )

    if not natives:
        return build_play_payload(
            valid=False,
            play=False,
            status="no_items",
            requested=requested,
            actual=0,
            media_player=media_player,
            media_player_name=media_player_name,
            error="No item IDs were provided.",
        )

    playback_plan = [normalize_jellyfin_item(item) for item in natives]
    return await _execute_plan(
        hass,
        runtime,
        playback_plan,
        args,
        media_player=media_player,
        media_player_name=media_player_name,
        requested=requested,
    )


async def _play_similar_to_current(
    hass: Any,
    runtime: JellyfinAssistRuntime,
    args: Mapping[str, Any],
    *,
    media_player: str,
    media_player_name: str,
) -> dict[str, Any]:
    """Play songs similar to the current song (D6/AC9, Audio-only).

    Chain: current item from the queue -> native re-query for its genres ->
    ``ids_for_genre`` (normalized genre keys) -> valid catalog audio IDs ->
    the shared playback tail. The payload always reports
    ``similarity="genre_family"``; movie/TV similarity is out of scope
    because the genre index is Audio-only.
    """
    target = args.get("requested_count")
    if not isinstance(target, int) or target < 1:
        target = 1

    current_result = await async_whats_playing(
        hass, runtime, media_player=media_player
    )
    current = current_result.get("item") if isinstance(current_result, Mapping) else None
    current_id = ""
    if isinstance(current, Mapping):
        current_id = _text(current.get("id")) or _text(current.get("Id"))
    if not current_id:
        return build_play_payload(
            valid=False,
            play=False,
            status="no_current_item",
            requested=target,
            actual=0,
            media_player=media_player,
            media_player_name=media_player_name,
            error=(
                "Nothing is currently playing, so there is no song to "
                "compare against."
            ),
        )

    try:
        native_current = await async_get_native_item(runtime, current_id)
    except Exception:  # noqa: BLE001 - a stale current song is reported.
        native_current = None
    raw_genres = (
        native_current.get("Genres") if isinstance(native_current, Mapping) else None
    )

    index = getattr(getattr(runtime, "catalog_manager", None), "index", None)
    candidate_ids: set[str] = set()
    if index is not None and isinstance(raw_genres, (list, tuple)):
        for genre in raw_genres:
            # The genre index is keyed by normalized genre names.
            genre_norm = normalize_genre_name(_text(genre))
            if genre_norm:
                candidate_ids.update(index.ids_for_genre(genre_norm))
    candidate_ids.discard(current_id)

    selected_ids = sorted(candidate_ids)[:target]
    if not selected_ids:
        return build_play_payload(
            valid=False,
            play=False,
            status="no_similar_items",
            requested=target,
            actual=0,
            media_player=media_player,
            media_player_name=media_player_name,
            similarity="genre_family",
            error="No other catalog songs share the current song's genres.",
        )

    natives, _stale_ids = await _requery_native(runtime, selected_ids)
    if not natives:
        return build_play_payload(
            valid=False,
            play=False,
            status="no_similar_items",
            requested=target,
            actual=0,
            media_player=media_player,
            media_player_name=media_player_name,
            similarity="genre_family",
            error="No similar catalog items are currently available.",
        )

    playback_plan = [normalize_jellyfin_item(item) for item in natives]
    return await _execute_plan(
        hass,
        runtime,
        playback_plan,
        args,
        media_player=media_player,
        media_player_name=media_player_name,
        requested=target,
        similarity="genre_family",
    )


async def async_jma_play(
    hass: Any, runtime: JellyfinAssistRuntime, tool_args: Any
) -> dict[str, Any]:
    """Execute a ``jma.play`` tool call and return its JSON payload.

    Order is fixed by the acceptance criteria: coerce args, resolve the
    player (D11/AC11), then validate IDs (D7/AC2) and execute (AC3/AC9).
    Any failure returns a payload; nothing is raised.
    """
    args, error = coerce_play_args(tool_args)
    if error:
        return build_play_payload(
            valid=False, play=False, status="invalid_args", error=error
        )

    item_ids = list(args.get("item_ids") or [])
    requested = args.get("requested_count")
    if not isinstance(requested, int) or requested < 1:
        requested = len(item_ids) or 1

    # D11/AC11: player resolution is the FIRST action, before any catalog
    # validation or queue access.
    resolution = await _resolve_player(
        hass, runtime, _text(args.get("media_player"))
    )
    if not resolution["resolved"]:
        if resolution["ambiguous"]:
            return build_play_payload(
                valid=False,
                play=False,
                status="ambiguous",
                requested=requested,
                error=resolution["error"],
                candidates=resolution["candidates"],
            )
        return build_play_payload(
            valid=False,
            play=False,
            status="not_found",
            requested=requested,
            error=resolution["error"],
        )

    media_player = resolution["entity_id"]
    media_player_name = resolution["name"]

    if bool(args.get("similar_to_current", False)):
        return await _play_similar_to_current(
            hass,
            runtime,
            args,
            media_player=media_player,
            media_player_name=media_player_name,
        )
    return await _play_item_ids(
        hass,
        runtime,
        args,
        media_player=media_player,
        media_player_name=media_player_name,
    )


async def async_jma_queue(
    hass: Any, runtime: JellyfinAssistRuntime, tool_args: Any
) -> dict[str, Any]:
    """Execute a ``jma.queue`` tool call and return its JSON payload.

    Status/shuffle/repeat/clear reuse the existing ``queue_control`` entry
    points after the same D11 player resolution. A missing queue client is
    a 503 ``unavailable`` outcome (AC5); bad arguments never reach the
    queue.
    """
    args, error = coerce_queue_args(tool_args)
    if error:
        return {
            "success": False,
            "status": "invalid_args",
            "message": error,
            "error": error,
        }
    action = _text(args.get("action"))

    resolution = await _resolve_player(
        hass, runtime, _text(args.get("media_player"))
    )
    resolution_map = {
        "entity_id": resolution["entity_id"],
        "name": resolution["name"],
    }
    if not resolution["resolved"]:
        status = "ambiguous" if resolution["ambiguous"] else "not_found"
        payload: dict[str, Any] = {
            "action": action,
            "media_player": "",
            "success": False,
            "status": status,
            "message": resolution["error"],
            "error": resolution["error"],
        }
        if resolution["ambiguous"]:
            payload["candidates"] = resolution["candidates"]
        return payload

    if getattr(runtime, "queue_client", None) is None:
        # AC5: a missing queue client is a 503 outcome, not a crash.
        return build_queue_payload(
            action=action, resolution=resolution_map, result=None
        )

    media_player = resolution["entity_id"]
    if action == "status":
        result = await async_queue_status(hass, runtime, media_player=media_player)
    elif action == "shuffle":
        result = await async_shuffle_queue(hass, runtime, media_player=media_player)
    elif action == "repeat":
        result = await async_repeat_set(
            hass,
            runtime,
            media_player=media_player,
            repeat_mode=_text(args.get("repeat_mode")),
        )
    else:
        result = await async_clear_queue(hass, runtime, media_player=media_player)
    return build_queue_payload(
        action=action, resolution=resolution_map, result=result
    )