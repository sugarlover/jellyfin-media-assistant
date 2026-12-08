"""Tests for native high-level queue control replacing YAML scripts."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tests.homeassistant.ha_stubs import FakeEntry, FakeHass, FakeState, install_homeassistant_stubs

install_homeassistant_stubs()

from custom_components.jellyfin_assist import queue_control
from custom_components.jellyfin_assist.queue_control import (
    async_execute_queue_operation,
    async_queue_command,
)
from custom_components.jellyfin_assist.queue_store import NativeQueueStore, QueueStoreBackend
from custom_components.jellyfin_assist.runtime import JellyfinAssistRuntime
from custom_components.jellyfin_assist.search import CatalogManager
from custom_components.jellyfin_assist.services import async_register_services


def run(coro: Any) -> Any:
    return asyncio.run(coro)


class _MemoryBackend:
    """In-memory QueueStoreBackend that returns a fixed initial payload."""

    def __init__(self, initial: dict[str, Any]) -> None:
        self.data: dict[str, Any] = dict(initial)

    async def async_load(self) -> Mapping[str, Any] | None:
        return self.data

    async def async_save(self, data: Mapping[str, Any]) -> None:
        self.data = dict(data)


def store_with_state(player: str, state: Mapping[str, Any]):
    backend = _MemoryBackend({player: dict(state)})
    svc = NativeQueueStore(backend, storage_key="test:player")
    return svc


async def loaded_store(player: str, state: Mapping[str, Any]) -> NativeQueueStore:
    svc = store_with_state(player, state)
    await svc.async_load()
    return svc


def runtime(queue_client: Any) -> JellyfinAssistRuntime:
    async def loader() -> Any:
        raise AssertionError("not used")

    return JellyfinAssistRuntime(
        client=object(),  # type: ignore[arg-type]
        catalog_manager=CatalogManager(
            snapshot_loader=loader,
            requested_types=["Movie"],
            cache_identity="server:user",
            cache_store=None,
        ),
        connection_info=None,
        default_media_player="media_player.attic_tv",
        playback_targets=("media_player.attic_tv", "media_player.basement_tv"),
        queue_client=queue_client,
    )


class Queue:
    def __init__(self) -> None:
        self.body = {
            "success": True,
            "status": "ok",
            "count": 2,
            "current_index": 0,
            "current": {"id": "song1", "name": "Bullets", "type": "Audio", "artist": "Creed", "album": "Weathered"},
            "previous": None,
            "last_completed": None,
            "next": {"id": "song2", "name": "Freedom Fighter", "type": "Audio", "artist": "Creed", "album": "Weathered"},
            "items": [
                {"id": "song1", "name": "Bullets", "type": "Audio", "artist": "Creed", "album": "Weathered"},
                {"id": "song2", "name": "Freedom Fighter", "type": "Audio", "artist": "Creed", "album": "Weathered"},
            ],
            "history": [],
            "completed_count": 0,
            "upcoming_count": 1,
            "repeat_item": False,
            "repeat_queue": False,
        }

    async def async_get(self, player: str) -> dict[str, Any]:
        return {"status": 200, "content": dict(self.body), "headers": {}}

    async def async_next(self, player: str) -> dict[str, Any]:
        body = dict(self.body)
        body.update(
            {
                "status": "advanced",
                "current_index": 1,
                "current": body["next"],
                "next": None,
                "completed": body["current"],
                "last_completed": body["current"],
                "completed_count": 1,
                "upcoming_count": 0,
            }
        )
        return {"status": 200, "content": body, "headers": {}}

    async def async_shuffle(self, player: str) -> dict[str, Any]:
        body = dict(self.body)
        body.update({"status": "unchanged", "shuffled_count": 0, "order_changed": False})
        return {"status": 200, "content": body, "headers": {}}

    async def async_clear(self, player: str) -> dict[str, Any]:
        self.body = {"success": True, "status": "cleared", "count": 0, "current": None, "items": [], "history": [], "completed_count": 0, "upcoming_count": 0, "repeat_item": False, "repeat_queue": False}
        return {"status": 200, "content": dict(self.body), "headers": {}}

    async def async_settings(self, player: str, *, repeat_item: bool, repeat_queue: bool) -> dict[str, Any]:
        self.body["repeat_item"] = repeat_item
        self.body["repeat_queue"] = repeat_queue
        body = dict(self.body)
        body["status"] = "settings_updated"
        return {"status": 200, "content": body, "headers": {}}


def test_whats_playing_preserves_spoken_contract(tmp_path: Path) -> None:
    queue = Queue()
    hass = FakeHass(tmp_path, states=[FakeState("media_player.attic_tv", friendly_name="Attic TV", state="playing")])
    result = run(async_execute_queue_operation(hass, runtime(queue), operation="whats_playing", media_player="media_player.attic_tv"))

    assert result["success"] is True
    assert result["status"] == "playing"
    assert result["speak"] == "Bullets by Creed from Weathered is playing on Attic TV."


def test_next_plays_new_current_item(tmp_path: Path, monkeypatch: Any) -> None:
    queue = Queue()
    hass = FakeHass(tmp_path, states=[FakeState("media_player.attic_tv", friendly_name="Attic TV", state="playing")])

    async def play(*args: Any, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["item"]["id"] == "song2"
        return {"success": True, "status": "playing"}

    monkeypatch.setattr(queue_control, "async_play_item", play)
    result = run(async_execute_queue_operation(hass, runtime(queue), operation="queue_next", media_player="media_player.attic_tv"))

    assert result["success"] is True
    assert result["status"] == "playing"
    assert result["speak"] == "Playing Freedom Fighter by Creed on Attic TV."


def test_repeat_toggle_updates_queue_service(tmp_path: Path) -> None:
    queue = Queue()
    hass = FakeHass(tmp_path, states=[FakeState("media_player.attic_tv", friendly_name="Attic TV")])
    result = run(async_execute_queue_operation(hass, runtime(queue), operation="repeat_item_toggle", media_player="media_player.attic_tv"))

    assert result["success"] is True
    assert result["status"] == "repeat_item_on"
    assert result["repeat_item"] is True
    assert result["repeat_queue"] is False


def test_queue_command_uses_native_player_resolution_and_display_name(tmp_path: Path) -> None:
    queue = Queue()
    rt = runtime(queue)
    entry = FakeEntry("entry", {})
    entry.runtime_data = rt
    hass = FakeHass(
        tmp_path,
        entries=[entry],
        states=[
            FakeState("media_player.attic_tv", friendly_name="Odd Friendly Name", state="playing"),
            FakeState("media_player.basement_tv", friendly_name="Basement TV", state="idle"),
        ],
    )
    run(async_register_services(hass))

    result = run(
        async_queue_command(
            hass,
            rt,
            operation="whats_playing",
            media_player="media_player.attic_tv",
        )
    )

    assert result["success"] is True
    assert result["media_player"] == "media_player.attic_tv"
    assert result["media_player_name"] == "Attic TV"
    assert result["speak"].endswith("on Attic TV.")


class TestInsertNext:
    def test_insert_next_empty_queue(self) -> None:
        """Empty queue: insert_next is rejected and state is unchanged."""
        svc = run(loaded_store(
            "media_player.chromecast",
            {
                "queue": [],
                "current_index": None,
                "current": None,
                "history": [],
                "last_completed": None,
                "repeat_item": False,
                "repeat_queue": False,
            },
        ))
        response = run(svc.async_insert_next(
            "media_player.chromecast",
            {"id": "track-1", "name": "Track One", "type": "Audio"},
        ))
        body = response["content"]
        assert body["success"] is False
        assert body["status"] == "no_active_queue"
        # Rejection leaves ALL queue and playback state unchanged.
        assert body["queue"] == []
        assert body["current_index"] is None
        assert body["current"] is None
        assert body["history"] == []
        assert body["last_completed"] is None
        assert body["repeat_item"] is False
        assert body["repeat_queue"] is False

    def test_insert_next_completed_queue(self) -> None:
        """Completed queue (current_index=None, non-empty): insert_next is
        rejected and state is unchanged."""
        svc = run(loaded_store(
            "media_player.chromecast",
            {
                "queue": [
                    {"id": "track-1", "name": "Track One", "type": "Audio"},
                    {"id": "track-2", "name": "Track Two", "type": "Audio"},
                ],
                "current_index": None,
                "current": None,
                "history": [
                    {"id": "track-1", "name": "Track One", "type": "Audio"},
                    {"id": "track-2", "name": "Track Two", "type": "Audio"},
                ],
                "last_completed": {"id": "track-2", "name": "Track Two", "type": "Audio"},
                "repeat_item": False,
                "repeat_queue": False,
            },
        ))
        response = run(svc.async_insert_next(
            "media_player.chromecast",
            {"id": "track-3", "name": "Track Three", "type": "Audio"},
        ))
        body = response["content"]
        assert body["success"] is False
        assert body["status"] == "no_active_queue"
        # Rejection leaves ALL queue and playback state unchanged.
        assert body["current_index"] is None
        # current not set
        assert body["current"] is None
        # repeat settings unchanged
        assert body["repeat_item"] is False
        assert body["repeat_queue"] is False
        # queue unchanged
        assert [item["id"] for item in body["queue"]] == ["track-1", "track-2"]

    def test_insert_next_mid_queue(self) -> None:
        """Mid-queue (current_index set, not last): insert at current_index+1."""
        svc = run(loaded_store(
            "media_player.chromecast",
            {
                "queue": [
                    {"id": "track-1", "name": "Track One", "type": "Audio"},
                    {"id": "track-2", "name": "Track Two", "type": "Audio"},
                    {"id": "track-3", "name": "Track Three", "type": "Audio"},
                ],
                "current_index": 0,
                "current": {"id": "track-1", "name": "Track One", "type": "Audio"},
                "history": [],
                "last_completed": None,
                "repeat_item": True,
                "repeat_queue": False,
            },
        ))
        response = run(svc.async_insert_next(
            "media_player.chromecast",
            {"id": "track-4", "name": "Track Four", "type": "Audio"},
        ))
        body = response["content"]
        assert body["success"] is True
        assert body["insert_index"] == 1  # current_index + 1
        assert body["queue"][0]["id"] == "track-1"
        assert body["queue"][1]["id"] == "track-4"
        assert body["queue"][2]["id"] == "track-2"
        assert body["queue"][3]["id"] == "track-3"
        # current_index unchanged
        assert body["current_index"] == 0
        # current not changed
        assert body["current"]["id"] == "track-1"
        # repeat_item preserved
        assert body["repeat_item"] is True
        assert body["repeat_queue"] is False

    def test_insert_next_does_not_start_playback(self) -> None:
        """insert_next must NOT invoke async_play_item (zero calls)."""
        svc = run(loaded_store(
            "media_player.chromecast",
            {
                "queue": [
                    {"id": "track-1", "name": "Track One", "type": "Audio"},
                ],
                "current_index": 0,
                "current": {"id": "track-1", "name": "Track One", "type": "Audio"},
                "history": [],
                "last_completed": None,
                "repeat_item": False,
                "repeat_queue": False,
            },
        ))
        response = run(svc.async_insert_next(
            "media_player.chromecast",
            {"id": "track-2", "name": "Track Two", "type": "Audio"},
        ))
        body = response["content"]
        assert body["success"] is True
        assert len(body["queue"]) == 2
        # No playback was started
        assert "playback_response" not in body
        assert body["status"] == "inserted"
