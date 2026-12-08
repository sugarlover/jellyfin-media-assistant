"""Tests for external acceptance corrections B1–B6.

Each test targets one specific defect:
  B1 — schema accepts insert_next
  B2 — Jellyfin record conversion in shared playback path
  B3 — async_insert_next → async_next state
  B4 — playlist tracking preserved through insert_next
  B5 — MusicGenre catalog None guard
  B6 — voice intent player-name pattern
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Mapping

import pytest

from tests.homeassistant.ha_stubs import (
    FakeEntry,
    FakeHass,
    FakeRegistryEntry,
    FakeState,
    ServiceCall,
    ServiceValidationError,
    SupportsResponse,
    _Marker,
    install_homeassistant_stubs,
)

install_homeassistant_stubs()

from custom_components.jellyfin_assist.api import JellyfinApiError
from custom_components.jellyfin_assist.runtime import JellyfinAssistRuntime
from custom_components.jellyfin_assist.search import (
    CatalogLoadStopReason,
    CatalogManager,
    CatalogSnapshot,
)
from custom_components.jellyfin_assist.services import async_register_services


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# B1 — MEDIA_ORCHESTRATOR_SCHEMA accepts insert_next
# ---------------------------------------------------------------------------

def test_b1_registered_schema_accepts_insert_next(tmp_path: Path) -> None:
    """The registered vol schema must accept operation='insert_next'."""
    entry = FakeEntry("entry-1", {})
    entry.runtime_data = build_b1_runtime()
    hass = FakeHass(tmp_path, entries=[entry])
    run(async_register_services(hass))

    registered = hass.services.registered[("jellyfin_assist", "media_orchestrator")]
    validator = registered["schema"]

    # Invoke the registered validator directly with operation=insert_next.
    # The validator must NOT raise for this valid operation.
    data = {
        "config_entry_id": "entry-1",
        "operation": "insert_next",
        "query": "Some Song",
    }
    # The vol validator is a callable; calling it with valid data should
    # return the data (or at least not raise vol.Invalid).
    result = validator(data)
    assert result["operation"] == "insert_next"


def test_b1_registered_schema_still_rejects_invalid_operations(tmp_path: Path) -> None:
    """The registered vol schema's operation constraint must not include
    arbitrary values — verify the vol.In tuple contains exactly the
    expected operations and nothing else."""
    entry = FakeEntry("entry-1", {})
    entry.runtime_data = build_b1_runtime()
    hass = FakeHass(tmp_path, entries=[entry])
    run(async_register_services(hass))

    registered = hass.services.registered[("jellyfin_assist", "media_orchestrator")]
    schema = registered["schema"]

    # The schema's internal dict maps the operation key to a vol.In marker:
    # ("in", ("play", "add", "resume", "insert_next")).
    # Walk the schema to find the operation constraint.
    inner = schema.schema
    for key, value in inner.items():
        if isinstance(key, _Marker) and key.key == "operation":
            constraint = value
            break
    else:
        # Fallback: check by iterating all values for the "in" marker.
        constraint = None
        for value in inner.values():
            if isinstance(value, tuple) and value and value[0] == "in":
                constraint = value
                break
        assert constraint is not None, "No vol.In constraint found for operation"

    label, allowed = constraint
    assert label == "in"
    # The allowed set must be exactly the four valid operations.
    assert set(allowed) == {"play", "add", "resume", "insert_next"}
    # "bogus_operation" must NOT be in the allowed set.
    assert "bogus_operation" not in allowed


def build_b1_runtime() -> JellyfinAssistRuntime:
    snapshot = CatalogSnapshot(
        requested_types=("Audio",),
        items=({"Id": "a1", "Name": "Song", "Type": "Audio"},),
        pages=(),
        raw_item_count=1,
        duplicate_item_count=0,
        missing_id_count=0,
        server_overflow_item_count=0,
        stop_reason=CatalogLoadStopReason.COMPLETE,
    )

    async def loader() -> CatalogSnapshot:
        return snapshot

    manager = CatalogManager(
        snapshot_loader=loader,
        requested_types=["Audio"],
        cache_identity="server:user",
        cache_store=None,
    )
    run(manager.async_refresh())
    return JellyfinAssistRuntime(
        client=object(),
        catalog_manager=manager,
        connection_info=None,
        user_id="USER-1",
        default_media_player="media_player.example",
        playback_targets=("media_player.example",),
        queue_client=None,
    )


# ---------------------------------------------------------------------------
# B3 — async_insert_next → async_next state
# ---------------------------------------------------------------------------

def _make_queue_store() -> Any:
    from custom_components.jellyfin_assist.queue_store import NativeQueueStore

    class MemoryBackend:
        def __init__(self) -> None:
            self._data: dict[str, Any] = {}

        async def async_load(self) -> dict[str, Any] | None:
            return None

        async def async_save(self, data: Any) -> None:
            self._data = dict(data)

    store = NativeQueueStore(MemoryBackend(), storage_key="test")
    run(store.async_load())
    return store


def test_b3r3_insert_into_active_queue_preserves_order_and_next_advances() -> None:
    """B3 (r3): active queue [A,B,C,D] with B current; insert X → [A,B,X,C,D]
    and the next advancement selects X. Insertion preserves queue order,
    current playback, history, repeat settings and playlist count."""
    store = _make_queue_store()
    for song in ("a", "b", "c", "d"):
        run(store.async_add("p1", {"id": song, "name": song, "type": "Audio"}))
    run(store.async_next("p1"))  # current → b

    result = run(store.async_insert_next("p1", {"id": "x", "name": "x", "type": "Audio"}))
    assert result["content"]["success"] is True
    assert result["content"]["status"] == "inserted"

    get = run(store.async_get("p1"))["content"]
    assert [item["id"] for item in get["queue"]] == ["a", "b", "x", "c", "d"]
    # Current playback and history unchanged by the insertion.
    assert get["current"]["id"] == "b"
    assert get["current_index"] == 1
    assert [item["id"] for item in get["history"]] == ["a"]

    next_result = run(store.async_next("p1"))["content"]
    assert next_result["success"] is True
    assert next_result["current"]["id"] == "x"
    assert next_result["current_index"] == 2


def test_b3r3_insert_next_rejected_on_empty_queue_state_unchanged() -> None:
    """B3 (r3): insert_next on an empty queue is rejected gracefully and
    leaves ALL queue and playback state unchanged."""
    store = _make_queue_store()
    before = run(store.async_get("p1"))["content"]

    result = run(store.async_insert_next("p1", {"id": "x", "name": "x", "type": "Audio"}))
    assert result["content"]["success"] is False
    assert result["content"]["status"] == "no_active_queue"
    assert "no active queue" in result["content"]["message"].lower()

    after = run(store.async_get("p1"))["content"]
    for key in ("queue", "current_index", "current", "history", "last_completed",
               "repeat_item", "repeat_queue", "count", "completed_count"):
        assert after[key] == before[key], f"state field {key!r} changed on rejection"


def test_b3r3_insert_next_rejected_on_completed_queue_state_unchanged() -> None:
    """B3 (r3): insert_next on a completed queue (no valid current item)
    is rejected gracefully and leaves ALL queue and playback state unchanged."""
    store = _make_queue_store()
    run(store.async_add("p1", {"id": "s1", "name": "Song 1", "type": "Audio"}))
    run(store.async_add("p1", {"id": "s2", "name": "Song 2", "type": "Audio"}))
    run(store.async_next("p1"))  # advances to s2
    run(store.async_next("p1"))  # completes the queue
    before = run(store.async_get("p1"))["content"]
    assert before["current_index"] is None and before["current"] is None

    result = run(store.async_insert_next("p1", {"id": "s3", "name": "Song 3", "type": "Audio"}))
    assert result["content"]["success"] is False
    assert result["content"]["status"] == "no_active_queue"
    assert "no active queue" in result["content"]["message"].lower()

    after = run(store.async_get("p1"))["content"]
    for key in ("queue", "current_index", "current", "history", "last_completed",
               "repeat_item", "repeat_queue", "count", "completed_count"):
        assert after[key] == before[key], f"state field {key!r} changed on rejection"


def test_b3_insert_does_not_start_playback_at_insertion_time() -> None:
    """B3 (r3): insert_next into an active queue must NOT start playback and
    must change nothing except the inserted queue item."""
    store = _make_queue_store()
    for song in ("a", "b", "c", "d"):
        run(store.async_add("p1", {"id": song, "name": song, "type": "Audio"}))
    run(store.async_next("p1"))  # current → b

    before = run(store.async_get("p1"))["content"]

    result = run(store.async_insert_next("p1", {"id": "x", "name": "x", "type": "Audio"}))
    assert result["content"]["success"] is True

    after = run(store.async_get("p1"))["content"]
    # Playback not started: the current item and its index are unchanged.
    assert after["current"] == before["current"]
    assert after["current"]["id"] == "b"
    assert after["current_index"] == before["current_index"]
    # History, repeat settings and last_completed unchanged.
    assert after["history"] == before["history"]
    assert after["last_completed"] == before["last_completed"]
    assert after["repeat_item"] == before["repeat_item"]
    assert after["repeat_queue"] == before["repeat_queue"]
    # The queue differs only by the inserted item at current_index + 1.
    assert [item["id"] for item in after["queue"]] == ["a", "b", "x", "c", "d"]
    assert after["count"] == before["count"] + 1


# ---------------------------------------------------------------------------
# B5 — MusicGenre catalog None guard
# ---------------------------------------------------------------------------

def test_b5_music_genre_none_catalog_returns_not_found(
    monkeypatch: Any,
) -> None:
    """B5: MusicGenre with catalog_manager.index=None must return a
    graceful ``not_found`` response WITHOUT any destructive queue
    mutations (no clear, no add, no state mutation)."""
    from custom_components.jellyfin_assist import orchestration
    from custom_components.jellyfin_assist.orchestration import async_media_orchestrator

    # Build a runtime with a catalog_manager whose index is None
    # (the guard target: ``runtime.catalog_manager.index is None``).
    async def loader() -> Any:
        raise AssertionError("catalog loader must not be called")

    manager = CatalogManager(
        snapshot_loader=loader,
        requested_types=["Audio"],
        cache_identity="server:user",
        cache_store=None,
    )
    # Do NOT call manager.async_refresh() — index stays None.
    runtime = JellyfinAssistRuntime(
        client=object(),
        catalog_manager=manager,
        connection_info=None,
        user_id="USER-1",
        default_media_player="media_player.example",
        playback_targets=("media_player.example",),
        queue_client=None,
    )
    # Confirm the guard target is reached: index is None.
    assert runtime.catalog_manager.index is None

    # Patch player resolution to return a valid resolution so the
    # MusicGenre branch is reached (not exited at player resolution).
    async def action(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "success": True,
            "media_player": "media_player.example",
            "media_player_name": "Example",
            "query": "rock",
            "media_type": "MusicGenre",
        }

    monkeypatch.setattr(orchestration, "_action", action)

    result = run(
        async_media_orchestrator(
            None,
            runtime,
            query="rock",
            media_type="MusicGenre",
            media_player="media_player.example",
        )
    )

    # Must be a graceful not_found response, not an exception.
    assert result is not None
    assert result["success"] is False
    assert result["status"] == "not_found"

    # No destructive queue mutations: no playback_plan with items.
    plan = result.get("playback_plan")
    assert plan is None or len(plan) == 0

    # No queue operations happened (no queue_response key).
    assert "queue_response" not in result


def tmp_path_factory() -> Path:
    import tempfile
    return Path(tempfile.mkdtemp())


# ---------------------------------------------------------------------------
# B4 — playlist tracking preserved through insert_next
# ---------------------------------------------------------------------------

def _build_b4_runtime() -> JellyfinAssistRuntime:
    """Build a runtime seeded with a non-null ``queued_playlist_id``."""
    snapshot = CatalogSnapshot(
        requested_types=("Audio",),
        items=({"Id": "a1", "Name": "Song", "Type": "Audio"},),
        pages=(),
        raw_item_count=1,
        duplicate_item_count=0,
        missing_id_count=0,
        server_overflow_item_count=0,
        stop_reason=CatalogLoadStopReason.COMPLETE,
    )

    async def loader() -> CatalogSnapshot:
        return snapshot

    manager = CatalogManager(
        snapshot_loader=loader,
        requested_types=["Audio"],
        cache_identity="server:user",
        cache_store=None,
    )
    run(manager.async_refresh())
    runtime = JellyfinAssistRuntime(
        client=object(),
        catalog_manager=manager,
        connection_info=None,
        user_id="USER-1",
        default_media_player="media_player.example",
        playback_targets=("media_player.example",),
        queue_client=None,
    )
    # B4: seed a non-null playlist origin so preservation can be observed.
    runtime.queued_playlist_id = "playlist123"
    return runtime


def test_b4_insert_next_preserves_queued_playlist_id_success(
    monkeypatch: Any,
) -> None:
    """B4: a SUCCESSFUL insert_next resolution must leave
    ``queued_playlist_id`` intact (not cleared to None)."""
    from custom_components.jellyfin_assist import orchestration
    from custom_components.jellyfin_assist.orchestration import async_media_orchestrator

    runtime = _build_b4_runtime()
    assert runtime.queued_playlist_id == "playlist123"

    async def action(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "success": True,
            "media_player": "media_player.example",
            "media_player_name": "Example",
            "query": "Bullets",
        }

    async def resolver(*args: Any, **kwargs: Any) -> dict[str, Any]:
        item = {"id": "song-1", "name": "Bullets", "type": "Audio", "artist_name": "Creed"}
        return {
            "success": True,
            "status": "resolved",
            "intent": "Audio",
            "query": "Bullets",
            "jellyfin_id": "song-1",
            "item": item,
            "items": [item],
            "playback_plan": [item],
        }

    async def insert_next(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"success": True, "status": "inserted"}

    monkeypatch.setattr(orchestration, "_action", action)
    monkeypatch.setattr(orchestration, "async_resolve_media_intent", resolver)
    monkeypatch.setattr(orchestration, "async_queue_insert_next_item", insert_next)

    result = run(
        async_media_orchestrator(
            None,
            runtime,
            query="Bullets",
            media_player="media_player.example",
            operation="insert_next",
            media_type="Audio",
        )
    )
    assert result["success"] is True
    assert result["status"] == "inserted"
    # B4 — the playlist origin must survive a successful insert_next.
    assert runtime.queued_playlist_id == "playlist123"


def test_b4_insert_next_preserves_queued_playlist_id_unsuccessful(
    monkeypatch: Any,
) -> None:
    """B4: an UNSUCCESSFUL insert_next resolution must ALSO leave
    ``queued_playlist_id`` intact. The playlist origin survives even when
    the resolution fails."""
    from custom_components.jellyfin_assist import orchestration
    from custom_components.jellyfin_assist.orchestration import async_media_orchestrator

    runtime = _build_b4_runtime()
    assert runtime.queued_playlist_id == "playlist123"

    async def action(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "success": True,
            "media_player": "media_player.example",
            "media_player_name": "Example",
            "query": "Bullets",
        }

    async def resolver(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"success": False, "status": "no_results", "intent": "Audio", "query": "Bullets"}

    async def insert_next(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("insert_next must not run when resolution fails")

    monkeypatch.setattr(orchestration, "_action", action)
    monkeypatch.setattr(orchestration, "async_resolve_media_intent", resolver)
    monkeypatch.setattr(orchestration, "async_queue_insert_next_item", insert_next)

    result = run(
        async_media_orchestrator(
            None,
            runtime,
            query="Bullets",
            media_player="media_player.example",
            operation="insert_next",
            media_type="Audio",
        )
    )
    assert result["success"] is False
    # B4 — even an unsuccessful resolution must not clear the origin.
    assert runtime.queued_playlist_id == "playlist123"


def test_b4_non_insert_next_clears_queued_playlist_id(
    monkeypatch: Any,
) -> None:
    """B4 (regression guard): a NON-insert_next operation must still clear
    ``queued_playlist_id`` — confirming the preservation is scoped to
    insert_next only, not a blanket no-op."""
    from custom_components.jellyfin_assist import orchestration
    from custom_components.jellyfin_assist.orchestration import async_media_orchestrator

    runtime = _build_b4_runtime()
    assert runtime.queued_playlist_id == "playlist123"

    async def action(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "success": True,
            "media_player": "media_player.example",
            "media_player_name": "Example",
            "query": "Bullets",
        }

    async def resolver(*args: Any, **kwargs: Any) -> dict[str, Any]:
        item = {"id": "song-1", "name": "Bullets", "type": "Audio", "artist_name": "Creed"}
        return {
            "success": True,
            "status": "resolved",
            "intent": "Audio",
            "query": "Bullets",
            "jellyfin_id": "song-1",
            "item": item,
            "items": [item],
            "playback_plan": [item],
        }

    monkeypatch.setattr(orchestration, "_action", action)
    monkeypatch.setattr(orchestration, "async_resolve_media_intent", resolver)
    monkeypatch.setattr(
        orchestration,
        "_async_execute_playback_plan",
        _b4_playback_plan_result,
    )

    run(
        async_media_orchestrator(
            None,
            runtime,
            query="Bullets",
            media_player="media_player.example",
            operation="play",
            media_type="Audio",
        )
    )
    # A play operation clears the playlist origin.
    assert runtime.queued_playlist_id is None


async def _b4_playback_plan_result(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return {
        "success": True,
        "status": "playing",
        "operation": "play",
        "intent": "Audio",
        "query": "Bullets",
        "message": "Playing.",
    }


def _build_b4_pending_runtime() -> JellyfinAssistRuntime:
    """Build a runtime seeded with a non-null ``queued_playlist_id`` and a
    pending ``insert_next`` selection, so the pending arm of
    ``async_play_pending_media`` can be exercised in isolation."""
    runtime = _build_b4_runtime()
    assert runtime.queued_playlist_id == "playlist123"
    runtime.pending_selection = {
        "items": [
            {
                "id": "song-1",
                "name": "Bullets",
                "type": "Audio",
                "artist_name": "Creed",
            }
        ],
        "media_player": "media_player.example",
        "operation": "insert_next",
        "query": "Bullets",
        "intent": "Audio",
    }
    return runtime


def test_b4_pending_insert_next_preserves_queued_playlist_id_success(
    monkeypatch: Any,
) -> None:
    """B4: the PENDING insert_next arm of ``async_play_pending_media`` must
    leave ``queued_playlist_id`` intact after a successful insert.

    The pending branch calls ``async_queue_insert_next_item`` directly and
    never re-enters ``async_media_orchestrator``, so the direct-path guard at
    ``:1680`` is bypassed — the pending arm needs its own guard.
    """
    from custom_components.jellyfin_assist import orchestration
    from custom_components.jellyfin_assist.orchestration import async_play_pending_media

    runtime = _build_b4_pending_runtime()
    assert runtime.queued_playlist_id == "playlist123"

    async def get_native_item(runtime_arg: Any, item_id: Any) -> dict[str, Any]:
        return {"Id": "song-1", "Name": "Bullets", "Type": "Audio"}

    async def insert_next(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"success": True, "status": "inserted"}

    monkeypatch.setattr(orchestration, "async_get_native_item", get_native_item)
    monkeypatch.setattr(orchestration, "async_queue_insert_next_item", insert_next)

    result = run(async_play_pending_media(None, runtime, selection=1))
    assert result["success"] is True
    assert result["status"] == "inserted"
    # B4 — the playlist origin must survive a successful pending insert_next.
    assert runtime.queued_playlist_id == "playlist123"


def test_b4_pending_insert_next_preserves_queued_playlist_id_unsuccessful(
    monkeypatch: Any,
) -> None:
    """B4: the PENDING insert_next arm must ALSO leave ``queued_playlist_id``
    intact when the insert resolution fails.

    An ``async_queue_insert_next_item`` failure is a reachable
    unsuccessful-resolution path through the pending arm, and the plan
    requires the origin to survive it too.
    """
    from custom_components.jellyfin_assist import orchestration
    from custom_components.jellyfin_assist.orchestration import async_play_pending_media

    runtime = _build_b4_pending_runtime()
    assert runtime.queued_playlist_id == "playlist123"

    async def get_native_item(runtime_arg: Any, item_id: Any) -> dict[str, Any]:
        return {"Id": "song-1", "Name": "Bullets", "Type": "Audio"}

    async def insert_next(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"success": False, "status": "queue_insert_failed"}

    monkeypatch.setattr(orchestration, "async_get_native_item", get_native_item)
    monkeypatch.setattr(orchestration, "async_queue_insert_next_item", insert_next)

    result = run(async_play_pending_media(None, runtime, selection=1))
    assert result["success"] is False
    assert result["status"] == "queue_insert_failed"
    # B4 — even a failed pending resolution must not clear the origin.
    assert runtime.queued_playlist_id == "playlist123"


def test_b4_pending_play_clears_queued_playlist_id(
    monkeypatch: Any,
) -> None:
    """B4 (regression guard): a NON-insert_next pending operation must still
    clear ``queued_playlist_id`` — confirming the pending-arm preservation
    is scoped to insert_next only, not a blanket no-op."""
    from custom_components.jellyfin_assist import orchestration
    from custom_components.jellyfin_assist.orchestration import async_play_pending_media

    runtime = _build_b4_runtime()
    assert runtime.queued_playlist_id == "playlist123"
    runtime.pending_selection = {
        "items": [
            {
                "id": "song-1",
                "name": "Bullets",
                "type": "Audio",
                "artist_name": "Creed",
            }
        ],
        "media_player": "media_player.example",
        "operation": "play",
        "query": "Bullets",
        "intent": "Audio",
    }

    async def get_native_item(runtime_arg: Any, item_id: Any) -> dict[str, Any]:
        return {"Id": "song-1", "Name": "Bullets", "Type": "Audio"}

    async def prepare_play_session(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"success": True}

    async def action(*args: Any, **kwargs: Any) -> dict[str, Any]:
        data = args[2] if len(args) >= 3 and isinstance(args[2], Mapping) else {}
        return {
            "status": 200,
            "content": {"success": True, "operation": data.get("operation", "play")},
        }

    monkeypatch.setattr(orchestration, "async_get_native_item", get_native_item)
    monkeypatch.setattr(orchestration, "async_prepare_play_session", prepare_play_session)
    monkeypatch.setattr(orchestration, "_action", action)

    run(async_play_pending_media(None, runtime, selection=1))
    # A play operation clears the playlist origin.
    assert runtime.queued_playlist_id is None


# ---------------------------------------------------------------------------
# B6 — voice intent player-name pattern
# ---------------------------------------------------------------------------

def test_b6_add_song_next_on_player_sentence_recognized() -> None:
    """'Add the song X next on media server' must be recognized by the
    voice sentence pattern and routed to insert_next intent.

    Exercises the actual sentence → intent resolution path:
    1. The YAML must contain a pattern with {media_player_request} (wildcard
       player-name slot) for JellyfinAssistMusicSongAddNext.
    2. build_voice_script_call with media_player_request slot must produce
       operation=insert_next with the player name carried.
    3. Wildcard collision: 'add the song X next' (no player) must still
       route to insert_next.
    """
    from custom_components.jellyfin_assist.voice import (
        INTENT_MUSIC_SONG_ADD_NEXT,
        build_voice_script_call,
    )
    import yaml

    yaml_path = (
        Path(__file__).resolve().parents[2]
        / "custom_components/jellyfin_assist/"
        "custom_sentences/en/jellyfin_assist_media.yaml"
    )
    with yaml_path.open() as f:
        patterns = yaml.safe_load(f)

    # 1. Find a pattern for JellyfinAssistMusicSongAddNext that uses
    #    {media_player_request} (the wildcard player-name slot) and
    #    includes "next on" (not "'s queue").
    intent_block = patterns["intents"][INTENT_MUSIC_SONG_ADD_NEXT]
    found = False
    for block in intent_block["data"]:
        for pattern in block["sentences"]:
            if "next on {media_player_request}" in pattern and "'s queue" not in pattern:
                found = True
                break
        if found:
            break
    assert found, (
        "No sentence pattern matching 'add the song X next on {media_player_request}' "
        "found in the voice YAML for JellyfinAssistMusicSongAddNext."
    )

    # 2. Exercise the voice intent resolution path: a sentence like
    #    "add the song Bullets next on media server" would be matched by HA
    #    to JellyfinAssistMusicSongAddNext with slots:
    #      song_request = "Bullets"
    #      media_player_request = "media server"
    #    The handler must produce operation=insert_next with the player.
    call = build_voice_script_call(
        INTENT_MUSIC_SONG_ADD_NEXT,
        {
            "song_request": "Bullets",
            "media_player_request": "media server",
        },
    )
    assert call.service == "media_orchestrator"
    assert call.domain == "jellyfin_assist"
    assert call.data["query"] == "Bullets"
    assert call.data["media_type"] == "Audio"
    assert call.data["operation"] == "insert_next"
    # The player name from the wildcard slot must be carried through.
    assert call.data["media_player"] == "media server"

    # 3. Wildcard collision: 'add the song X next' (no player) must still
    #    route to insert_next with an empty player.
    call_no_player = build_voice_script_call(
        INTENT_MUSIC_SONG_ADD_NEXT,
        {"song_request": "Bullets"},
    )
    assert call_no_player.data["operation"] == "insert_next"
    assert call_no_player.data["media_player"] == ""
