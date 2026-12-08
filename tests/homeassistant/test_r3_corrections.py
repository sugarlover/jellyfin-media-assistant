"""Tests for external acceptance r3 corrections.

Each test targets one specific defect:
  B3 — insert_next simplified to active-queue-only (see
       test_b1_to_b6_corrections.py, `test_b3r3_*` and
       `test_b3_insert_does_not_start_playback_at_insertion_time`)
  B7 — ordinary queue [A, B, A, C] plays every occurrence in order
  B8 — pending insert_next after media-player selection routes through
       async_media_orchestrator with query + operation intact
"""

from __future__ import annotations

import asyncio
from typing import Any

from tests.homeassistant.ha_stubs import (
    FakeHass,
    install_homeassistant_stubs,
)

install_homeassistant_stubs()


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def _tmp() -> Any:
    import tempfile

    from pathlib import Path

    return Path(tempfile.mkdtemp())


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


# ---------------------------------------------------------------------------
# B7 — ordinary queue plays every occurrence in order
# ---------------------------------------------------------------------------

def test_b7r3_ordinary_queue_with_duplicate_plays_every_occurrence() -> None:
    """B7 (r3): queue [A, B, A, C] must play A, B, A, C in order — the
    duplicate A is a legitimate occurrence and must NOT be skipped by
    any history-ID filtering."""
    store = _make_queue_store()
    for song in ("a", "b", "a", "c"):
        run(store.async_add("p1", {"id": song, "name": song, "type": "Audio"}))

    observed: list[str] = []
    # First add sets current to A (index 0) without playback having advanced.
    observed.append("a")
    for _ in range(3):
        result = run(store.async_next("p1"))
        content = result["content"]
        assert content["success"] is True
        observed.append(content["current"]["id"])

    # Every occurrence played in order — the duplicate A was NOT skipped.
    assert observed == ["a", "b", "a", "c"]

    # The final advancement completes the last item: `current` clears but
    # the advance itself succeeds (final-completion branch).
    final = run(store.async_next("p1"))["content"]
    assert final["success"] is True
    assert final["current"] is None
    assert final["current_index"] is None
    assert [item["id"] for item in final["history"]] == ["a", "b", "a", "c"]


def test_b7r3_repeat_item_behavior_unchanged() -> None:
    """B7 (r3) regression: repeat_item keeps the finished item as current
    and does not append it to history (no completion counted)."""
    store = _make_queue_store()
    run(store.async_add("p1", {"id": "s1", "name": "Song 1", "type": "Audio"}))
    run(store.async_add("p1", {"id": "s2", "name": "Song 2", "type": "Audio"}))
    run(
        store.async_settings(
            "p1", repeat_item=True, repeat_queue=False
        )
    )

    result = run(store.async_next("p1"))["content"]
    assert result["success"] is True
    # repeat_item: the finished item becomes `current` again; index unchanged.
    assert result["current"]["id"] == "s1"
    assert result["current_index"] == 0
    assert result["history"] == []


def test_b7r3_repeat_queue_behavior_unchanged() -> None:
    """B7 (r3) regression: repeat_queue wraps back to the start with the
    history cleared."""
    store = _make_queue_store()
    run(store.async_add("p1", {"id": "s1", "name": "Song 1", "type": "Audio"}))
    run(store.async_add("p1", {"id": "s2", "name": "Song 2", "type": "Audio"}))
    run(
        store.async_settings(
            "p1", repeat_item=False, repeat_queue=True
        )
    )

    result = run(store.async_next("p1"))["content"]
    assert result["success"] is True
    assert result["current"]["id"] == "s2"
    result = run(store.async_next("p1"))["content"]
    assert result["success"] is True
    # Wrapped back to the first item with the history cleared.
    assert result["current"]["id"] == "s1"
    assert result["current_index"] == 0
    assert result["history"] == []


# ---------------------------------------------------------------------------
# B8 — pending insert_next routing after media-player selection
# ---------------------------------------------------------------------------

def test_b8r3_const_classification_excludes_insert_next() -> None:
    """B8 (r3): ``insert_next`` must NOT be classified as a queue-command
    operation (it is a media operation routed by async_media_orchestrator)."""
    from custom_components.jellyfin_assist.const import (
        QUEUE_PLAYER_OPERATIONS,
    )

    assert "insert_next" not in QUEUE_PLAYER_OPERATIONS
    # The remaining queue-command operations are unchanged.
    for operation in (
        "queue_next",
        "whats_playing",
        "what_just_played",
        "queue_status",
        "queue_clear",
        "queue_shuffle",
        "repeat_item_enable",
        "repeat_queue_enable",
        "repeat_off",
        "repeat_item_toggle",
        "repeat_queue_toggle",
        "resume",
    ):
        assert operation in QUEUE_PLAYER_OPERATIONS


def test_b8r3_pending_insert_next_routes_through_media_orchestrator(
    monkeypatch: Any,
) -> None:
    """B8 (r3): a pending ``insert_next`` after media-player selection must
    route through ``async_media_orchestrator`` with the song query and
    operation preserved — NOT through ``async_queue_command``."""
    from custom_components.jellyfin_assist import orchestration

    hass = FakeHass(_tmp())

    async def action(*args: Any, **kwargs: Any) -> dict[str, Any]:
        assert args[2] == "resume_media_request"
        return {
            "success": True,
            "operation": "insert_next",
            "query": "Bullets",
            "media_player": "media_player.attic_tv",
            "media_player_name": "Attic TV",
            "media_type": "Audio",
        }

    async def queue_command(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError(
            "async_queue_command must not be used for pending insert_next"
        )

    captured: dict[str, Any] = {}

    async def orchestrator(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"success": True, "status": "inserted", "message": "Inserted"}

    monkeypatch.setattr(orchestration, "_action", action)
    monkeypatch.setattr(orchestration, "async_queue_command", queue_command)
    monkeypatch.setattr(orchestration, "async_media_orchestrator", orchestrator)

    result = run(
        orchestration.async_resume_pending_media_request(
            hass, None, media_player="Attic TV"
        )
    )
    assert result["success"] is True
    # The media orchestrator received the query and operation intact.
    assert captured["query"] == "Bullets"
    assert captured["operation"] == "insert_next"
    assert captured["media_player"] == "media_player.attic_tv"
    assert captured["media_player_display_name"] == "Attic TV"
    assert captured["media_type"] == "Audio"


def test_b8r3_pending_queue_operation_still_routes_to_queue_command(
    monkeypatch: Any,
) -> None:
    """B8 (r3) regression guard: a pending ``queue_status`` (a true
    queue-command operation) must still route through
    ``async_queue_command`` — the B8 fix only removed ``insert_next``
    from the queue-command classification."""
    from custom_components.jellyfin_assist import orchestration

    hass = FakeHass(_tmp())

    async def action(*args: Any, **kwargs: Any) -> dict[str, Any]:
        assert args[2] == "resume_media_request"
        return {
            "success": True,
            "operation": "queue_status",
            "media_player": "media_player.attic_tv",
            "media_player_name": "Attic TV",
        }

    captured: dict[str, Any] = {}

    async def queue_command(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"success": True, "status": "ok", "message": "Queue ready"}

    async def orchestrator(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError(
            "async_media_orchestrator must not be used for pending queue_status"
        )

    monkeypatch.setattr(orchestration, "_action", action)
    monkeypatch.setattr(orchestration, "async_queue_command", queue_command)
    monkeypatch.setattr(orchestration, "async_media_orchestrator", orchestrator)

    result = run(
        orchestration.async_resume_pending_media_request(
            hass, None, media_player="Attic TV"
        )
    )
    assert result["success"] is True
    assert captured["operation"] == "queue_status"
    assert captured["media_player"] == "media_player.attic_tv"


def test_b8r3_direct_insert_next_request_unchanged(
    monkeypatch: Any,
) -> None:
    """B8 (r3) regression guard: a DIRECT insert_next request must still
    flow into ``async_media_orchestrator`` with operation=insert_next and
    the song query intact (the direct path predates the B8 fix and must
    not be disturbed by it)."""
    from custom_components.jellyfin_assist import orchestration

    hass = FakeHass(_tmp())

    async def action(*args: Any, **kwargs: Any) -> dict[str, Any]:
        assert args[2] == "resolve_media_player"
        return {
            "success": True,
            "media_player": "media_player.attic_tv",
            "media_player_name": "Attic TV",
            "query": "Bullets",
        }

    async def resolver(*args: Any, **kwargs: Any) -> dict[str, Any]:
        item = {
            "id": "song-1",
            "name": "Bullets",
            "type": "Audio",
        }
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
        assert kwargs["item"]["id"] == "song-1"
        assert kwargs["media_player"] == "media_player.attic_tv"
        return {"success": True, "status": "inserted"}

    monkeypatch.setattr(orchestration, "_action", action)
    monkeypatch.setattr(orchestration, "async_resolve_media_intent", resolver)
    monkeypatch.setattr(orchestration, "async_queue_command", _no_call)
    monkeypatch.setattr(orchestration, "async_queue_insert_next_item", insert_next)

    result = run(
        orchestration.async_media_orchestrator(
            hass, None,
            query="Bullets",
            media_player="media_player.attic_tv",
            operation="insert_next",
            media_type="Audio",
        )
    )
    assert result["success"] is True
    assert result["status"] == "inserted"


async def _no_call(*args: Any, **kwargs: Any) -> dict[str, Any]:
    raise AssertionError("async_queue_command must not run for insert_next")


def test_b8r3_pending_song_selection_routing_unchanged(monkeypatch: Any) -> None:
    """B8 (r3) regression guard: a pending ``play`` (song) selection must
    still route through ``async_media_orchestrator`` with the song query
    and operation preserved."""
    from custom_components.jellyfin_assist import orchestration

    hass = FakeHass(_tmp())

    async def action(*args: Any, **kwargs: Any) -> dict[str, Any]:
        assert args[2] == "resume_media_request"
        return {
            "success": True,
            "operation": "play",
            "query": "Bullets",
            "media_player": "media_player.attic_tv",
            "media_player_name": "Attic TV",
            "media_type": "Audio",
        }

    captured: dict[str, Any] = {}

    async def orchestrator(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"success": True, "status": "playing", "message": "Playing"}

    async def queue_command(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError(
            "async_queue_command must not be used for pending play"
        )

    monkeypatch.setattr(orchestration, "_action", action)
    monkeypatch.setattr(orchestration, "async_queue_command", queue_command)
    monkeypatch.setattr(orchestration, "async_media_orchestrator", orchestrator)

    result = run(
        orchestration.async_resume_pending_media_request(
            hass, None, media_player="Attic TV"
        )
    )
    assert result["success"] is True
    assert captured["query"] == "Bullets"
    assert captured["operation"] == "play"
    assert captured["media_player"] == "media_player.attic_tv"
