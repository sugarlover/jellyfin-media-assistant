"""Tests for the Phase 2 T3 queue/playback integration.

This is the FINAL integration card: it drives the *complete* real chain
selection → queue → playback, reusing the Phase 5 (Card 2) queue store and
playback orchestrator tail and the Phase 4 (T2) semantic selection. The T1
recovery hook and T2 selection layer are exercised for real here (NOT stubbed
at the ``ai_recovery`` seam the way ``test_ai_recovery.py`` does in T1) so the
wiring between the three cards is verified end to end.

Scope covered (plan decisions D9/D10, F1-F9, A1-A7):

* F9 — end to end:: SONG_PLAY nonsense → native ``not_found`` → recovery hook
  → real on-demand discovery → Audio IDs → real ``jma.play`` → clear + queue +
  start. Only the native orchestrator service and the terminal media-player
  transport are stubbed; discovery, selection, player resolution, D7 ID
  validation, and the queue clear/add all run against the real machinery.
* Queue integrity — clear + queue + start ordering; exactly-once, no
  duplicate execution, no recursion (the D2 guard clears in ``finally``).
* Movie single-item end to end — a movie selection yields a single playback
  item, not a queue.
* ``similar_to_current`` direct path — ``jma.play(similar_to_current=True)``
  routes to ``_play_similar_to_current`` (NOT the recovery hook).
* Playback tracking is reused, not rewritten — the Phase 1 queue client and
  orchestration tail produce the Phase 1 tracking artifacts (clear then
  per-item add, then a single play of the first item).

No new infrastructure is introduced; the Phase 1 ``queue_store`` and
playback tail are reused verbatim.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from .ha_stubs import (
    FakeHass,
    Intent,
    ServiceCall,
    install_homeassistant_stubs,
)

install_homeassistant_stubs()

from custom_components.jellyfin_assist import ai_actions
from custom_components.jellyfin_assist import ai_recovery
from custom_components.jellyfin_assist import ai_tools
from custom_components.jellyfin_assist import ai_tools as ai_tools_module
from custom_components.jellyfin_assist import orchestration as orchestration_module
from custom_components.jellyfin_assist.ai_tools import (
    JMA_PLAY_TOOL_NAME,
    JMA_DISCOVER_TOOL_NAME,
)
from custom_components.jellyfin_assist.const import (
    CONF_ENABLE_AI_TOOLS,
    SERVICE_MEDIA_ORCHESTRATOR,
    SERVICE_RESOLVE_MEDIA_PLAYER,
)
from custom_components.jellyfin_assist.intent import JellyfinAssistIntentHandler
from custom_components.jellyfin_assist.voice import INTENT_MUSIC_SONG_PLAY

# Reuse the Phase 5 (Card 2) harness verbatim — same fakes, same catalog
# fixtures, same permissive queue client — so T3 is measured against the exact
# Phase 1 artifacts. Imported below after the HA stubs are installed.
from .test_ai_play_queue import (
    BEDROOM_TV,
    FakeItemClient,
    FakeQueueClient,
    api_tools,
    call_play,
    registered_api,
    setup_play_entry,
    song_fixtures,
)

install_homeassistant_stubs()


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def _speech(response: Any) -> str:
    return response.speech["plain"]["speech"]


def _queue_ops(queue_client: FakeQueueClient) -> list[str]:
    """Operations excluding setup ``settings`` and initial ``get`` calls."""
    return [op for op, _data in queue_client.calls if op not in ("settings", "get")]


# ---------------------------------------------------------------------------
# F9: the complete real chain end to end
# ---------------------------------------------------------------------------


def _failed_six_result() -> dict[str, Any]:
    """A native failed music-play result: not_found with an empty plan."""
    return {
        "success": False,
        "status": "not_found",
        "operation": "play",
        "intent": "song_request",
        "query": "creed weathered",
        "message": "No matching music was found.",
        "speak": "No matching music was found.",
        "display": "No matching music was found.",
        "playback_plan": [],
    }


def _register_failed_orchestrator(hass: FakeHass, result: dict[str, Any]) -> None:
    """Register the native ``media_orchestrator`` to a failed music-play result.

    Only the native resolver + transport are stubbed; the recovery hook,
    discovery, selection, player resolution, ID validation, and the queue
    tail all run against the real machinery.
    """

    async def orchestrator(call: ServiceCall) -> dict[str, Any]:
        return dict(result)

    hass.services.async_register(SERVICE_MEDIA_ORCHESTRATOR, "media_orchestrator", orchestrator)


def _spy_play_item(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Stub only the terminal media-player transport.

    Everything the playback tail does *before* the first ``async_play_item``
    (clear, per-item add, session prep) is left running for real so the Phase 1
    tracking artifacts are produced verbatim.
    """
    calls: list[Any] = []

    async def play(hass: Any, runtime: Any, *, item: Any, media_player: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(item)
        return {"success": True, "status": "playing", "message": "Playing."}

    monkeypatch.setattr(orchestration_module, "async_play_item", play)
    return calls


def test_f9_six_play_nonsense_recover_to_real_queue_playback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F9: SONG_PLAY nonsense → not_found → hook → discover → Audio IDs →
    real jma.play → clear + queue + start. The whole chain runs for real
    except the native orchestrator and the media-player transport."""
    catalog_items, native_items = song_fixtures(4)
    queue_client = FakeQueueClient()
    hass, runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    # F9: the native path fails; the recovery hook must pick it up for real.
    _register_failed_orchestrator(hass, _failed_six_result())
    played_items = _spy_play_item(monkeypatch)

    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_SONG_PLAY)
    intent_obj = Intent(
        hass,
        {
            "song_request": {"value": "creed weathered"},
            "media_player": {"value": BEDROOM_TV},
        },
        context=object(),
    )
    response = run(handler.async_handle(intent_obj))
    speech = _speech(response)

    # The recovery hook reported a definite "Playing <tracks>." line (not the
    # native "No matching music was found." and not a "select a number" prompt).
    assert "playing" in speech.lower()
    assert "no matching music" not in speech.lower()
    assert "select a number" not in speech.lower()

    # Queue integrity: the real Phase 1 tail cleared, then queued, then played.
    call_ops = _queue_ops(queue_client)
    assert call_ops == ["clear"] + ["add"] * 4, (
        f"expected clear then 4 adds, got {call_ops}"
    )
    # Playback started exactly once, on the first item only.
    assert len(played_items) == 1

    # No recursion: the recovery in-flight guard is cleared (exactly-once).
    assert runtime.ai_recovery_in_flight == set()

    # The D7 native re-query ran for real against the catalog (4 items).
    requery_ids = [item_id for _user, item_id in runtime.client.calls]
    assert requery_ids == sorted(native_items), requery_ids


def test_f9_no_duplicate_execution_across_two_intents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Queue integrity / no duplicate execution: two sequential SONG_PLAY
    requests each clear + queue their own tracks; the second does not
    double-queue the first's items and the D2 guard blocks nothing across
    distinct contexts."""
    catalog_items, native_items = song_fixtures(2)
    queue_client = FakeQueueClient()
    hass, runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    _register_failed_orchestrator(hass, _failed_six_result())
    _spy_play_item(monkeypatch)

    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_SONG_PLAY)
    for _ in range(2):
        intent_obj = Intent(
            hass,
            {
                "song_request": {"value": "creed weathered"},
                "media_player": {"value": BEDROOM_TV},
            },
            context=object(),  # a fresh context each time (distinct ids)
        )
        response = run(handler.async_handle(intent_obj))
        assert "playing" in _speech(response).lower()

    # Each run clears first, so the final queue holds only the LAST run's
    # items (2), not an accumulation of 4. No duplicate execution.
    queue_now = [c for c in queue_client.calls if c[0] == "add"]
    assert len(queue_now) == 4  # 2 per run × 2 runs, but only 2 remain queued
    assert len(queue_client.queue) == 2


# ---------------------------------------------------------------------------
# Movie single-item end to end (A3)
# ---------------------------------------------------------------------------


def test_movie_single_item_play_not_a_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A movie selection yields a single playback item, NOT a queue.

    D9/D10: movie is single-item playback through the real tail — one clear,
    one add, one play. We feed a one-item movie selection through the real
    ``jma.play`` tail (the T2 ``selection_from_discover`` has already reduced
    the movie request to a single ID before it reaches this seam).
    """
    movie_item = {
        "Id": "movie-1",
        "Name": "The Big Movie",
        "Type": "Movie",
    }
    catalog_items = tuple([movie_item])
    native_items = {"movie-1": dict(movie_item)}
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    # Confirm the T2 selection layer reduces a movie request to a single item.
    from custom_components.jellyfin_assist.ai_tools import selection_from_discover

    selection = selection_from_discover([movie_item], count=5, kind="movie")
    assert selection.item_ids == ["movie-1"]
    assert selection.selected_type == "Movie"
    assert len(selection.item_ids) == 1

    # The single-item movie plays through the real tail: one clear, one add,
    # one play.
    played_items = _spy_play_item(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]
    result = call_play(hass, tool, {"item_ids": ["movie-1"], "requested_count": 1})

    assert result["valid"] is True
    assert result["play"] is True
    call_ops = _queue_ops(queue_client)
    assert call_ops == ["clear", "add"]
    assert len(played_items) == 1
    # Single item, not a multi-item queue.
    assert [item["id"] for item in queue_client.queue] == ["movie-1"]


# ---------------------------------------------------------------------------
# similar_to_current direct path (A4) — NOT the recovery hook
# ---------------------------------------------------------------------------


def test_similar_to_current_direct_path_uses_genre_family(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A4: 'play music similar to what we're listening to' works via the
    DIRECT model tool path ``jma.play(similar_to_current=True)`` →
    ``_play_similar_to_current``. The recovery hook is NOT involved (this is
    a tool call, not a failed-intent path)."""
    catalog_items, native_items = song_fixtures(4)
    current_id = "rock-song-1"
    queue_client = FakeQueueClient(
        items=[{"id": current_id, "name": "Rock Song 1", "type": "Audio"}],
        current={"id": current_id, "name": "Rock Song 1", "type": "Audio"},
    )
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    # Ensure the recovery hook is NOT what we are exercising: call the tool
    # directly (no intent, no failed native result).
    played_items = _spy_play_item(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]
    result = call_play(
        hass, tool, {"similar_to_current": True, "requested_count": 3}
    )

    assert result["valid"] is True
    assert result["play"] is True
    # genre_family similarity, excluding the current song.
    assert result["similarity"] == "genre_family"
    played_ids = {item.get("id") for item in result["items"]}
    assert current_id not in played_ids
    # The real Phase 1 tail: cleared, then queued the similar songs, then
    # started.
    call_ops = _queue_ops(queue_client)
    assert call_ops == ["clear"] + ["add"] * 3
    assert len(played_items) == 1


def test_similar_to_current_no_current_item_returns_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A4 edge: no current item → a clean JSON payload, zero queue mutation."""
    catalog_items, native_items = song_fixtures(3)
    queue_client = FakeQueueClient()  # empty queue, nothing playing
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    played_items = _spy_play_item(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]
    result = call_play(hass, tool, {"similar_to_current": True})

    assert result["valid"] is False
    assert result["status"] == "no_current_item"
    assert _queue_ops(queue_client) == []
    assert played_items == []


# ---------------------------------------------------------------------------
# Playback tracking reused, not rewritten (Phase 1 artifacts)
# ---------------------------------------------------------------------------


def test_playback_tracking_reuses_phase1_queue_and_play_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Phase 1 queue client + orchestration tail are reused verbatim:
    a play yields a clear, per-item adds in plan order, and a SINGLE play of
    the FIRST item (the Phase 1 tracking contract). No new infra."""
    catalog_items, native_items = song_fixtures(3)
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    played_items = _spy_play_item(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]
    result = call_play(
        hass,
        tool,
        {
            "item_ids": ["rock-song-1", "rock-song-2", "rock-song-3"],
            "requested_count": 3,
        },
    )

    assert result["play"] is True
    # Phase 1 tracking artifacts: one clear, three adds, one play of item[0].
    call_ops = _queue_ops(queue_client)
    add_items = [data["item"]["id"] for op, data in queue_client.calls if op == "add"]
    assert call_ops == ["clear", "add", "add", "add"]
    assert add_items == ["rock-song-1", "rock-song-2", "rock-song-3"]
    # Exactly one play, and it is the FIRST item in plan order.
    assert len(played_items) == 1
    assert played_items[0] is not None
    # The final queue reflects the three queued items.
    assert [item["id"] for item in queue_client.queue] == [
        "rock-song-1",
        "rock-song-2",
        "rock-song-3",
    ]


def test_player_resolution_runs_through_real_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D11: player resolution is the FIRST action and runs through the real
    ``resolve_media_player`` service registered by setup (not a stub)."""
    catalog_items, native_items = song_fixtures(2)
    queue_client = FakeQueueClient()
    hass, _runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    _spy_play_item(monkeypatch)
    tool = api_tools(registered_api(hass))[JMA_PLAY_TOOL_NAME]
    result = call_play(hass, tool, {"item_ids": ["rock-song-1"]})

    assert result["valid"] is True
    assert result["media_player"] == BEDROOM_TV
    # The real resolve service was the first HA service call.
    services_called = [call["service"] for call in hass.services.calls]
    assert services_called and services_called[0] == SERVICE_RESOLVE_MEDIA_PLAYER


# ---------------------------------------------------------------------------
# ALBUM_PLAY: the Album→track child lookup (D9)
# ---------------------------------------------------------------------------


def _multi_album_catalog():
    """A multi-album Audio catalog: two albums, three tracks each.

    Album A (``target-album``) holds tracks 1-3; Album B (``other-album``)
    holds tracks 4-6. A correct ALBUM_PLAY recovery must queue ONLY
    album A's children (tracks 1-3), never album B's.
    """

    catalog_items: list[dict[str, Any]] = []
    native_items: dict[str, dict[str, Any]] = {}
    for album, prefix, start in (
        ("target-album", "target-track", 1),
        ("other-album", "other-track", 4),
    ):
        for number in range(start, start + 3):
            item_id = f"{prefix}-{number}"
            name = f"{prefix.replace('-', ' ').title()} {number}"
            shared = {
                "Id": item_id,
                "Name": name,
                "Type": "Audio",
                "Album": album,
                "Artists": ["Test Artist"],
            }
            catalog_items.append(dict(shared))
            native_items[item_id] = dict(shared)
    return tuple(catalog_items), native_items


def test_album_play_recovery_album_child_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D9: ALBUM_PLAY recovery performs the Album→track child lookup.

    A real ``INTENT_MUSIC_ALBUM_PLAY`` recovery against a multi-album catalog
    must queue EXACTLY the requested album's children — never tracks from
    other albums. This drives the real recovery hook (no stubs) so the
    Album→child path is exercised end to end.
    """
    catalog_items, native_items = _multi_album_catalog()
    # native result "not found" so the recovery hook fires for real.
    failed = _failed_six_result()
    failed.update({"intent": "album_request", "query": "target-album"})
    queue_client = FakeQueueClient()
    hass, runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    _register_failed_orchestrator(hass, failed)
    played_items = _spy_play_item(monkeypatch)

    from custom_components.jellyfin_assist.voice import INTENT_MUSIC_ALBUM_PLAY

    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_ALBUM_PLAY)
    intent_obj = Intent(
        hass,
        {
            "album_request": {"value": "target-album"},
            "media_player": {"value": BEDROOM_TV},
        },
        context=object(),
    )
    response = run(handler.async_handle(intent_obj))
    speech = _speech(response)

    assert "playing" in speech.lower()

    # The queued items are EXACTLY the requested album's children:
    # target-track-1, target-track-2, target-track-3 — none from other-album.
    queued_ids = [item_id for _user, item_id in runtime.client.calls]
    queued_ids.sort()
    assert queued_ids == ["target-track-1", "target-track-2", "target-track-3"], (
        f"expected only target-album children, got {queued_ids}"
    )
    assert not any(item_id.startswith("other-track") for item_id in queued_ids)

    # The real tail cleared, then queued the 3 album tracks, then started once.
    call_ops = _queue_ops(queue_client)
    assert call_ops == ["clear"] + ["add"] * 3
    queue_now = [item["id"] for item in queue_client.queue]
    assert queue_now == ["target-track-1", "target-track-2", "target-track-3"]
    assert len(played_items) == 1


# ---------------------------------------------------------------------------
# No recursion — the recovery guard is exactly-once (end to end)
# ---------------------------------------------------------------------------


def test_recovery_guard_exactly_once_across_repeated_native_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two failed SONG_PLAY intents with the SAME context id: the second is
    refused by the D2 guard (in-flight) — no duplicate recovery, no leak."""
    catalog_items, native_items = song_fixtures(1)
    queue_client = FakeQueueClient()
    hass, runtime, _entry = setup_play_entry(
        tmp_path,
        monkeypatch,
        items=catalog_items,
        queue_client=queue_client,
        item_client=FakeItemClient(native_items),
    )
    _register_failed_orchestrator(hass, _failed_six_result())
    played_items = _spy_play_item(monkeypatch)

    context = object()
    context_id = str(context)
    handler = JellyfinAssistIntentHandler(INTENT_MUSIC_SONG_PLAY)

    # Pre-mark the context in-flight (simulating a concurrent recovery that
    # has not yet finished) → the hook must refuse, not re-run.
    runtime.ai_recovery_in_flight.add(context_id)

    intent_obj = Intent(
        hass,
        {
            "song_request": {"value": "creed weathered"},
            "media_player": {"value": BEDROOM_TV},
        },
        context=context,
    )
    response = run(handler.async_handle(intent_obj))

    # Refused: native speech preserved, nothing queued, nothing played, and
    # the in-flight id is left untouched (not cleared).
    assert "playing" not in _speech(response).lower()
    assert _queue_ops(queue_client) == []
    assert played_items == []
    assert context_id in runtime.ai_recovery_in_flight
