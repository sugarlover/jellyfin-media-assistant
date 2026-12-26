"""Tests for native automatic queue advancement."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

from tests.homeassistant.ha_stubs import (
    FakeEntry,
    FakeHass,
    install_homeassistant_stubs,
)

install_homeassistant_stubs()

from custom_components.jellyfin_assist.advancement import (
    _async_mark_album_completion,
    _async_process_completion,
    _build_queue_advancement_handler,
    _estimate_playback_percent,
    _extract_jellyfin_id,
    _session_playback_percent,
    _update_playback_session,
    async_setup_queue_advancement,
)
from custom_components.jellyfin_assist.runtime import JellyfinAssistRuntime
from custom_components.jellyfin_assist.search import CatalogManager


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def runtime(
    queue_client: Any,
    *,
    targets: tuple[str, ...] = ("media_player.example",),
) -> JellyfinAssistRuntime:
    async def loader() -> Any:
        raise AssertionError("not used")

    return JellyfinAssistRuntime(
        client=RecordingPlayingClient(),  # type: ignore[arg-type]
        catalog_manager=CatalogManager(
            snapshot_loader=loader,
            requested_types=["Movie"],
            cache_identity="server:user",
            cache_store=None,
        ),
        connection_info=None,
        playback_targets=targets,
        queue_client=queue_client,
    )


def media_states(
    *,
    position: float = 95,
    duration: float = 100,
    content_id: str = "/Videos/abc123/",
) -> tuple[Any, Any]:
    started = datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc)
    updated = started + timedelta(seconds=position)
    ended = started + timedelta(seconds=duration)

    old_state = SimpleNamespace(
        entity_id="media_player.example",
        state="playing",
        last_changed=started,
        attributes={
            "friendly_name": "Example Player",
            "media_title": "Example Item",
            "media_position": position,
            "media_duration": duration,
            "media_position_updated_at": updated,
            "media_content_id": content_id,
        },
    )
    new_state = SimpleNamespace(
        entity_id="media_player.example",
        state="idle",
        last_changed=ended,
        attributes={},
    )

    return old_state, new_state


def metadata_poor_states(
    *,
    played_seconds: float = 100,
) -> tuple[Any, Any]:
    """Return HAVPE-like states with no playback metadata."""

    started = datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc)
    ended = started + timedelta(seconds=played_seconds)

    old_state = SimpleNamespace(
        entity_id="media_player.example",
        state="playing",
        last_changed=started,
        attributes={
            "friendly_name": "Home Assistant Voice Media Player",
        },
    )
    new_state = SimpleNamespace(
        entity_id="media_player.example",
        state="idle",
        last_changed=ended,
        attributes={
            "friendly_name": "Home Assistant Voice Media Player",
        },
    )

    return old_state, new_state


def test_completion_estimate_preserves_automation_extrapolation() -> None:
    old_state, new_state = media_states(position=90, duration=100)

    assert _estimate_playback_percent(old_state, new_state) == 100.0


def test_completion_estimate_rejects_short_playback() -> None:
    old_state, new_state = media_states(position=20, duration=100)
    new_state.last_changed = old_state.last_changed + timedelta(seconds=25)

    assert _estimate_playback_percent(old_state, new_state) == 25.0


def test_extract_jellyfin_id_accepts_video_and_audio_urls() -> None:
    assert _extract_jellyfin_id("http://host/Videos/abc123/stream") == "abc123"
    assert _extract_jellyfin_id("/Audio/def456/") == "def456"
    assert _extract_jellyfin_id("https://example.invalid/nope") == ""


def test_session_playback_percent_uses_jellyfin_runtime() -> None:
    session = {
        "duration_seconds": 200.0,
        "accumulated_playing_seconds": 190.0,
    }

    assert _session_playback_percent(session) == 95.0


def test_session_playback_percent_rejects_missing_runtime() -> None:
    session = {
        "duration_seconds": 0.0,
        "accumulated_playing_seconds": 200.0,
    }

    assert _session_playback_percent(session) == 0.0


def test_session_playback_percent_caps_at_one_hundred() -> None:
    session = {
        "duration_seconds": 100.0,
        "accumulated_playing_seconds": 150.0,
    }

    assert _session_playback_percent(session) == 100.0


def test_playback_session_counts_only_actual_playing_time() -> None:
    rt = runtime(object())

    started = datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc)
    paused_at = started + timedelta(seconds=60)
    resumed_at = started + timedelta(seconds=300)
    ended_at = resumed_at + timedelta(seconds=125)

    rt.playback_sessions["media_player.example"] = {
        "item_id": "abc123",
        "requested_item_id": "abc123",
        "duration_seconds": 185.0,
        "accumulated_playing_seconds": 0.0,
        "playing_started_at": started,
    }

    playing_state = SimpleNamespace(
        state="playing",
        last_changed=started,
        attributes={},
    )
    paused_state = SimpleNamespace(
        state="paused",
        last_changed=paused_at,
        attributes={},
    )
    resumed_state = SimpleNamespace(
        state="playing",
        last_changed=resumed_at,
        attributes={},
    )
    idle_state = SimpleNamespace(
        state="idle",
        last_changed=ended_at,
        attributes={},
    )

    _update_playback_session(
        rt,
        player="media_player.example",
        old_state=playing_state,
        new_state=paused_state,
    )

    assert (
        rt.playback_sessions["media_player.example"][
            "accumulated_playing_seconds"
        ]
        == 60.0
    )
    assert (
        rt.playback_sessions["media_player.example"]["playing_started_at"]
        is None
    )

    _update_playback_session(
        rt,
        player="media_player.example",
        old_state=paused_state,
        new_state=resumed_state,
    )

    assert (
        rt.playback_sessions["media_player.example"]["playing_started_at"]
        == resumed_at
    )

    _update_playback_session(
        rt,
        player="media_player.example",
        old_state=resumed_state,
        new_state=idle_state,
    )

    session = rt.playback_sessions["media_player.example"]

    assert session["accumulated_playing_seconds"] == 185.0
    assert session["playing_started_at"] is None
    assert _session_playback_percent(session) == 100.0


def test_setup_tracks_all_configured_playback_targets(
    tmp_path: Path,
) -> None:
    hass = FakeHass(tmp_path)
    entry = FakeEntry("entry", {})
    rt = runtime(
        object(),
        targets=("media_player.one", "media_player.two"),
    )

    async_setup_queue_advancement(hass, entry, rt)

    assert hass.tracked_state_changes[0][0] == (
        "media_player.one",
        "media_player.two",
    )
    assert len(entry.unload_callbacks) == 2
    assert rt.queue_advancement_targets == (
        "media_player.one",
        "media_player.two",
    )


def test_confirmed_completion_advances_and_starts_next_item(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    class QueueClient:
        def __init__(self) -> None:
            self.next_calls = 0

        async def async_get(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {
                    "success": True,
                    "current": {
                        "id": "abc123",
                        "name": "Example Item",
                    },
                },
                "headers": {},
            }

        async def async_next(self, player: str) -> dict[str, Any]:
            self.next_calls += 1
            return {
                "status": 200,
                "content": {
                    "success": True,
                    "current": {
                        "id": "next456",
                        "name": "Next Item",
                        "type": "Audio",
                    },
                    "upcoming_count": 1,
                    "completed": {"id": "abc123"},
                },
                "headers": {},
            }

    queue = QueueClient()
    rt = runtime(queue)
    hass = FakeHass(tmp_path)

    played: list[dict[str, Any]] = []

    async def play(*args: Any, **kwargs: Any) -> dict[str, Any]:
        played.append(dict(kwargs))
        return {
            "success": True,
            "status": "playing",
        }

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.advancement.async_play_item",
        play,
    )

    old_state, new_state = media_states()

    run(
        _async_process_completion(
            hass,
            rt,
            player="media_player.example",
            old_state=old_state,
            new_state=new_state,
        )
    )

    assert queue.next_calls == 1
    assert played == [
        {
            "item": {
                "id": "next456",
                "name": "Next Item",
                "type": "Audio",
            },
            "media_player": "media_player.example",
        }
    ]
    assert rt.last_queue_advancement["status"] == "playing_next"
    assert (
        rt.last_queue_advancement["completion_method"]
        == "player_metadata"
    )


def test_metadata_poor_player_completion_advances_from_tracked_session(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """HAVPE-like players advance when tracked runtime confirms completion."""

    class QueueClient:
        def __init__(self) -> None:
            self.next_calls = 0

        async def async_get(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {
                    "success": True,
                    "current": {
                        "id": "abc123",
                        "name": "Example Item",
                    },
                },
                "headers": {},
            }

        async def async_next(self, player: str) -> dict[str, Any]:
            self.next_calls += 1
            return {
                "status": 200,
                "content": {
                    "success": True,
                    "current": {
                        "id": "next456",
                        "name": "Next Item",
                        "type": "Audio",
                    },
                    "upcoming_count": 1,
                    "completed": {"id": "abc123"},
                },
                "headers": {},
            }

    queue = QueueClient()
    rt = runtime(queue)
    hass = FakeHass(tmp_path)

    rt.playback_sessions["media_player.example"] = {
        "item_id": "abc123",
        "requested_item_id": "abc123",
        "duration_seconds": 100.0,
        "accumulated_playing_seconds": 100.0,
        "playing_started_at": None,
    }

    played: list[dict[str, Any]] = []

    async def play(*args: Any, **kwargs: Any) -> dict[str, Any]:
        played.append(dict(kwargs))
        return {
            "success": True,
            "status": "playing",
        }

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.advancement.async_play_item",
        play,
    )

    old_state, new_state = metadata_poor_states()

    run(
        _async_process_completion(
            hass,
            rt,
            player="media_player.example",
            old_state=old_state,
            new_state=new_state,
        )
    )

    assert queue.next_calls == 1
    assert played == [
        {
            "item": {
                "id": "next456",
                "name": "Next Item",
                "type": "Audio",
            },
            "media_player": "media_player.example",
        }
    ]
    assert rt.last_queue_advancement["status"] == "playing_next"
    assert (
        rt.last_queue_advancement["completion_method"]
        == "tracked_session"
    )
    assert "media_player.example" not in rt.playback_sessions


def test_metadata_poor_player_early_stop_does_not_advance(
    tmp_path: Path,
) -> None:
    """Stopping an HAVPE-like player early must remain Stop, not Next."""

    class QueueClient:
        def __init__(self) -> None:
            self.next_calls = 0

        async def async_get(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {
                    "success": True,
                    "current": {
                        "id": "abc123",
                        "name": "Example Item",
                    },
                },
                "headers": {},
            }

        async def async_next(self, player: str) -> dict[str, Any]:
            self.next_calls += 1
            raise AssertionError("must not advance")

    queue = QueueClient()
    rt = runtime(queue)
    hass = FakeHass(tmp_path)

    rt.playback_sessions["media_player.example"] = {
        "item_id": "abc123",
        "requested_item_id": "abc123",
        "duration_seconds": 100.0,
        "accumulated_playing_seconds": 25.0,
        "playing_started_at": None,
    }

    old_state, new_state = metadata_poor_states(
        played_seconds=25,
    )

    run(
        _async_process_completion(
            hass,
            rt,
            player="media_player.example",
            old_state=old_state,
            new_state=new_state,
        )
    )

    assert queue.next_calls == 0
    assert rt.last_queue_advancement["status"] == "completion_rejected"
    assert (
        rt.last_queue_advancement["session_playback_percent"]
        == 25.0
    )
    assert (
        rt.last_queue_advancement["session_item_id"]
        == "abc123"
    )
    assert "media_player.example" not in rt.playback_sessions


def test_metadata_poor_player_stale_item_does_not_advance(
    tmp_path: Path,
) -> None:
    """A completed stale session must not advance a different queue item."""

    class QueueClient:
        def __init__(self) -> None:
            self.next_calls = 0

        async def async_get(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {
                    "success": True,
                    "current": {
                        "id": "abc123",
                        "name": "Current Item",
                    },
                },
                "headers": {},
            }

        async def async_next(self, player: str) -> dict[str, Any]:
            self.next_calls += 1
            raise AssertionError("must not advance")

    queue = QueueClient()
    rt = runtime(queue)
    hass = FakeHass(tmp_path)

    rt.playback_sessions["media_player.example"] = {
        "item_id": "stale999",
        "requested_item_id": "stale999",
        "duration_seconds": 100.0,
        "accumulated_playing_seconds": 100.0,
        "playing_started_at": None,
    }

    old_state, new_state = metadata_poor_states()

    run(
        _async_process_completion(
            hass,
            rt,
            player="media_player.example",
            old_state=old_state,
            new_state=new_state,
        )
    )

    assert queue.next_calls == 0
    assert rt.last_queue_advancement["status"] == "completion_rejected"
    assert (
        rt.last_queue_advancement["session_playback_percent"]
        == 100.0
    )
    assert (
        rt.last_queue_advancement["session_item_id"]
        == "stale999"
    )
    assert (
        rt.last_queue_advancement["queue_current_id"]
        == "abc123"
    )
    assert "media_player.example" not in rt.playback_sessions


def test_tracked_session_does_not_override_conflicting_player_metadata(
    tmp_path: Path,
) -> None:
    """Fallback must not override metadata that identifies another item."""

    class QueueClient:
        def __init__(self) -> None:
            self.next_calls = 0

        async def async_get(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {
                    "success": True,
                    "current": {
                        "id": "abc123",
                        "name": "Current Item",
                    },
                },
                "headers": {},
            }

        async def async_next(self, player: str) -> dict[str, Any]:
            self.next_calls += 1
            raise AssertionError("must not advance")

    queue = QueueClient()
    rt = runtime(queue)
    hass = FakeHass(tmp_path)

    rt.playback_sessions["media_player.example"] = {
        "item_id": "abc123",
        "requested_item_id": "abc123",
        "duration_seconds": 100.0,
        "accumulated_playing_seconds": 100.0,
        "playing_started_at": None,
    }

    old_state, new_state = media_states(
        position=0,
        duration=100,
        content_id="/Audio/wrong999/",
    )
    new_state.last_changed = old_state.last_changed

    run(
        _async_process_completion(
            hass,
            rt,
            player="media_player.example",
            old_state=old_state,
            new_state=new_state,
        )
    )

    assert queue.next_calls == 0
    assert rt.last_queue_advancement["status"] == "completion_rejected"
    assert rt.last_queue_advancement["jellyfin_id"] == "wrong999"
    assert "media_player.example" not in rt.playback_sessions


def test_rejected_completion_does_not_advance(
    tmp_path: Path,
) -> None:
    class QueueClient:
        def __init__(self) -> None:
            self.next_calls = 0

        async def async_get(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {
                    "success": True,
                    "current": {
                        "id": "abc123",
                        "name": "Example Item",
                    },
                },
                "headers": {},
            }

        async def async_next(self, player: str) -> dict[str, Any]:
            self.next_calls += 1
            raise AssertionError("must not advance")

    queue = QueueClient()
    rt = runtime(queue)
    hass = FakeHass(tmp_path)

    old_state, new_state = media_states(
        position=20,
        duration=100,
    )
    new_state.last_changed = (
        old_state.last_changed
        + timedelta(seconds=25)
    )

    run(
        _async_process_completion(
            hass,
            rt,
            player="media_player.example",
            old_state=old_state,
            new_state=new_state,
        )
    )

    assert queue.next_calls == 0
    assert rt.last_queue_advancement["status"] == "completion_rejected"


def test_normal_queue_completion_is_silent(
    tmp_path: Path,
) -> None:
    class QueueClient:
        async def async_get(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {
                    "success": True,
                    "current": {
                        "id": "abc123",
                    },
                },
                "headers": {},
            }

        async def async_next(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {
                    "success": True,
                    "current": None,
                    "upcoming_count": 0,
                    "completed": {
                        "id": "abc123",
                    },
                },
                "headers": {},
            }

    rt = runtime(QueueClient())
    hass = FakeHass(tmp_path)

    old_state, new_state = media_states()

    run(
        _async_process_completion(
            hass,
            rt,
            player="media_player.example",
            old_state=old_state,
            new_state=new_state,
        )
    )

    assert hass.services.calls == []
    assert rt.last_queue_advancement["status"] == "queue_complete"
    assert (
        rt.last_queue_advancement["completion_method"]
        == "player_metadata"
    )


class RecordingPlayingClient:
    """Standalone client whose async_post_playing_items records calls."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.auth_refresh: Any = None

    async def async_post_playing_items(
        self,
        *,
        item_id: str,
        position_ticks: int,
        is_paused: bool,
        device_id: str = "jellyfin-assist",
        _async_auth_refresh: Any = None,
    ) -> None:
        self.auth_refresh = _async_auth_refresh
        self.calls.append(
            {
                "item_id": item_id,
                "position_ticks": position_ticks,
                "is_paused": is_paused,
                "device_id": device_id,
            }
        )


def runtime_with_client(client: Any) -> JellyfinAssistRuntime:
    async def loader() -> Any:
        raise AssertionError("not used")

    return JellyfinAssistRuntime(
        client=client,  # type: ignore[arg-type]
        catalog_manager=CatalogManager(
            snapshot_loader=loader,
            requested_types=["Movie"],
            cache_identity="server:user",
            cache_store=None,
        ),
        connection_info=None,
        playback_targets=("media_player.example",),
        queue_client=object(),
    )


def _session(
    *,
    duration_seconds: float,
    accumulated_playing_seconds: float,
    playing_started_at: Any = None,
) -> dict[str, Any]:
    return {
        "item_id": "abc123",
        "requested_item_id": "abc123",
        "duration_seconds": duration_seconds,
        "accumulated_playing_seconds": accumulated_playing_seconds,
        "playing_started_at": playing_started_at,
    }


def test_write_sync_on_pause_posts_tracked_position(tmp_path: Path) -> None:
    from custom_components.jellyfin_assist.advancement import (
        _async_write_sync_position,
    )

    client = RecordingPlayingClient()
    rt = runtime_with_client(client)
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=180.0,
        accumulated_playing_seconds=60.0,
    )
    hass = FakeHass(tmp_path)

    run(
        _async_write_sync_position(
            hass,
            rt,
            player="media_player.example",
            is_paused=True,
        )
    )

    assert client.calls == [
        {
            "item_id": "abc123",
            # 60s * 10_000_000 ticks/sec
            "position_ticks": 60.0 * 10_000_000,
            "is_paused": True,
            "device_id": "media_player.example",
        }
    ]


def test_write_sync_posts_live_in_progress_seconds_while_playing(
    tmp_path: Path,
) -> None:
    from custom_components.jellyfin_assist.advancement import (
        _async_write_sync_position,
    )

    client = RecordingPlayingClient()
    rt = runtime_with_client(client)
    # Set playing_started_at 90s in the past so the live-elapsed branch
    # resolves to 90s (int() truncates the sub-second drift).
    started = datetime.now(timezone.utc) - timedelta(seconds=90)
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=180.0,
        accumulated_playing_seconds=0.0,
        playing_started_at=started,
    )
    hass = FakeHass(tmp_path)

    run(
        _async_write_sync_position(
            hass,
            rt,
            player="media_player.example",
            is_paused=False,
        )
    )

    assert client.calls == [
        {
            "item_id": "abc123",
            # 90s of live elapsed * 10_000_000 ticks/sec
            "position_ticks": 90 * 10_000_000,
            "is_paused": False,
            "device_id": "media_player.example",
        }
    ]


def test_write_sync_skips_position_past_completion_threshold(
    tmp_path: Path,
) -> None:
    from custom_components.jellyfin_assist.advancement import (
        _async_write_sync_position,
    )

    client = RecordingPlayingClient()
    rt = runtime_with_client(client)
    # 100s out of 100s = 100% -> past the 95% threshold, must not write.
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=100.0,
        accumulated_playing_seconds=100.0,
    )
    hass = FakeHass(tmp_path)

    run(
        _async_write_sync_position(
            hass,
            rt,
            player="media_player.example",
            is_paused=True,
        )
    )

    assert client.calls == []


def test_write_sync_skips_when_no_session(tmp_path: Path) -> None:
    from custom_components.jellyfin_assist.advancement import (
        _async_write_sync_position,
    )

    client = RecordingPlayingClient()
    rt = runtime_with_client(client)
    hass = FakeHass(tmp_path)

    run(
        _async_write_sync_position(
            hass,
            rt,
            player="media_player.example",
            is_paused=True,
        )
    )

    assert client.calls == []


def test_periodic_write_sync_writes_only_players_that_are_playing(
    tmp_path: Path,
) -> None:
    from custom_components.jellyfin_assist.advancement import (
        _async_periodic_write_sync_tasks,
    )

    client = RecordingPlayingClient()
    rt = runtime_with_client(client)
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=180.0,
        accumulated_playing_seconds=90.0,
    )
    hass = FakeHass(tmp_path)
    hass.states.set("media_player.example", "playing", {})

    run(_async_periodic_write_sync_tasks(hass, rt))

    assert client.calls == [
        {
            "item_id": "abc123",
            "position_ticks": 90.0 * 10_000_000,
            "is_paused": False,
            "device_id": "media_player.example",
        }
    ]


def test_periodic_write_sync_skips_paused_players(
    tmp_path: Path,
) -> None:
    from custom_components.jellyfin_assist.advancement import (
        _async_periodic_write_sync_tasks,
    )

    client = RecordingPlayingClient()
    rt = runtime_with_client(client)
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=180.0,
        accumulated_playing_seconds=90.0,
    )
    hass = FakeHass(tmp_path)
    hass.states.set("media_player.example", "paused", {})

    run(_async_periodic_write_sync_tasks(hass, rt))

    assert client.calls == []


def test_setup_tracks_periodic_write_sync_with_keyword_args(
    tmp_path: Path,
) -> None:
    """Regression guard for the HA ``async_track_time_interval`` argument order.

    The HA core build deployed on this host exposes
    ``async_track_time_interval(hass, action, interval)`` — the reverse of
    upstream's ``async_track_time_interval(hass, interval, action)``. A
    positional call therefore drops ``timedelta(...)`` into the ``action``
    slot and the callback into ``interval``, which aborts entry setup with
    ``'function' object has no attribute 'total_seconds'``. The call site
    must use keyword args so it is immune to either parameter order.
    """
    from unittest.mock import patch

    from custom_components.jellyfin_assist.advancement import (
        PLAYBACK_WRITESYNC_INTERVAL_SECONDS,
    )

    hass = FakeHass(tmp_path)
    entry = FakeEntry("entry", {})
    rt = runtime(object())

    with patch(
        "custom_components.jellyfin_assist.advancement.async_track_time_interval"
    ) as tracker:
        async_setup_queue_advancement(hass, entry, rt)

    assert tracker.call_count == 1
    call = tracker.call_args
    # Only ``hass`` may be passed positionally; interval/action must be
    # keyword args so the call is immune to the parameter order.
    assert call.args == (hass,)
    interval = call.kwargs["interval"]
    action = call.kwargs["action"]
    # interval must be the timedelta and action the callback — not swapped.
    assert isinstance(interval, timedelta)
    assert interval == timedelta(seconds=PLAYBACK_WRITESYNC_INTERVAL_SECONDS)
    assert not isinstance(action, timedelta)
    assert callable(action)


def test_write_sync_passes_auth_refresh_to_client(tmp_path: Path) -> None:
    """The position write must hand the runtime's reauth trigger to the
    client so api.py can mint a fresh token on a 401 and retry."""
    from custom_components.jellyfin_assist.advancement import (
        _async_write_sync_position,
    )

    client = RecordingPlayingClient()
    rt = runtime_with_client(client)
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=180.0,
        accumulated_playing_seconds=60.0,
    )
    hass = FakeHass(tmp_path)

    run(
        _async_write_sync_position(
            hass,
            rt,
            player="media_player.example",
            is_paused=True,
        )
    )

    # The callback wired into the write is the runtime's reauth trigger.
    assert client.auth_refresh is not None

    run(client.auth_refresh())
    # It is a coroutine bound to the runtime.
    assert client.calls[0]["item_id"] == "abc123"


def test_runtime_trigger_reauth_starts_config_entry_reauth(
    tmp_path: Path,
) -> None:
    """runtime.async_trigger_reauth must call ConfigEntry.async_start_reauth
    (the HA reauth flow) when the entry+hass are bound; a failure must be
    swallowed, never raising into the sync loop."""
    from custom_components.jellyfin_assist.advancement import (
        _async_write_sync_position,
    )

    client = RecordingPlayingClient()
    rt = runtime_with_client(client)
    entry = FakeEntry("entry", {"server_url": "http://host", "api_key": "k"})
    rt.async_bind_entry(entry, object())
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=180.0,
        accumulated_playing_seconds=60.0,
    )
    hass = FakeHass(tmp_path)

    run(
        _async_write_sync_position(
            hass,
            rt,
            player="media_player.example",
            is_paused=True,
        )
    )

    # Fire the refresh callback exactly like api.py does on a 401.
    run(client.auth_refresh())

    assert entry.reauth_triggered is True


class SpyBackgroundEntry(FakeEntry):
    """FakeEntry variant that keeps background coroutines alive so tests
    can drive them and assert the write actually fires (FakeEntry closes
    them immediately)."""

    def async_create_background_task(
        self,
        hass: Any,
        coro: Any,
        name: str,
    ) -> None:
        self.background_tasks.append((name, coro))


def _drive_state_change(
    hass: FakeHass,
    old_state: Any,
    new_state: Any,
) -> None:
    """Invoke the registered state-change action with a minimal event."""

    action = hass.tracked_state_changes[0][1]
    event = SimpleNamespace(
        data={
            "entity_id": "media_player.example",
            "old_state": old_state,
            "new_state": new_state,
        }
    )
    action(event)


def _drive_background_tasks(entry: SpyBackgroundEntry) -> None:
    """Drive and drain every recorded background coroutine."""

    for _name, coro in entry.background_tasks:
        run(coro)


def test_final_write_fires_on_off(tmp_path: Path) -> None:
    """D3: off transition fires a final write (is_paused=True) before the
    session is popped."""

    client = RecordingPlayingClient()
    rt = runtime_with_client(client)
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=180.0,
        accumulated_playing_seconds=60.0,
    )
    hass = FakeHass(tmp_path)
    entry = SpyBackgroundEntry("entry", {})

    async_setup_queue_advancement(hass, entry, rt)

    old_state = SimpleNamespace(
        entity_id="media_player.example",
        state="playing",
        last_changed=datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc),
        attributes={},
    )
    new_state = SimpleNamespace(
        entity_id="media_player.example",
        state="off",
        last_changed=datetime(2026, 8, 8, 12, 1, tzinfo=timezone.utc),
        attributes={},
    )

    _drive_state_change(hass, old_state, new_state)

    # Session popped on off.
    assert "media_player.example" not in rt.playback_sessions
    # A play-sync background task was scheduled.
    assert any(
        "play sync" in name for name, _coro in entry.background_tasks
    )

    # Drive the tasks: the final write fires with the freshly-updated
    # position. _update_playback_session folded in the 60s transition
    # delta (transition_at - old_state.last_changed) before the snapshot,
    # so accumulated = 60 + 60 = 120s, is_paused=True.
    _drive_background_tasks(entry)
    assert client.calls == [
        {
            "item_id": "abc123",
            "position_ticks": 120.0 * 10_000_000,
            "is_paused": True,
            "device_id": "media_player.example",
        }
    ]


def test_final_write_fires_on_unavailable(tmp_path: Path) -> None:
    """D3: unavailable transition fires a final write before the session
    is popped."""

    client = RecordingPlayingClient()
    rt = runtime_with_client(client)
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=180.0,
        accumulated_playing_seconds=45.0,
    )
    hass = FakeHass(tmp_path)
    entry = SpyBackgroundEntry("entry", {})

    async_setup_queue_advancement(hass, entry, rt)

    old_state = SimpleNamespace(
        entity_id="media_player.example",
        state="playing",
        last_changed=datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc),
        attributes={},
    )
    new_state = SimpleNamespace(
        entity_id="media_player.example",
        state="unavailable",
        last_changed=datetime(2026, 8, 8, 12, 1, tzinfo=timezone.utc),
        attributes={},
    )

    _drive_state_change(hass, old_state, new_state)

    assert "media_player.example" not in rt.playback_sessions
    assert any(
        "play sync" in name for name, _coro in entry.background_tasks
    )

    # _update_playback_session folded in the 60s transition delta before
    # the snapshot, so accumulated = 45 + 60 = 105s, is_paused=True.
    _drive_background_tasks(entry)
    assert client.calls == [
        {
            "item_id": "abc123",
            "position_ticks": 105.0 * 10_000_000,
            "is_paused": True,
            "device_id": "media_player.example",
        }
    ]


def test_final_write_fires_on_non_completion_idle(tmp_path: Path) -> None:
    """D3: a non-completion idle transition (old_state not playing) fires a
    final write before the session is popped."""

    client = RecordingPlayingClient()
    rt = runtime_with_client(client)
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=180.0,
        accumulated_playing_seconds=30.0,
    )
    hass = FakeHass(tmp_path)
    entry = SpyBackgroundEntry("entry", {})

    async_setup_queue_advancement(hass, entry, rt)

    # old_state is NOT playing -> the non-completion idle path.
    old_state = SimpleNamespace(
        entity_id="media_player.example",
        state="paused",
        last_changed=datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc),
        attributes={},
    )
    new_state = SimpleNamespace(
        entity_id="media_player.example",
        state="idle",
        last_changed=datetime(2026, 8, 8, 12, 1, tzinfo=timezone.utc),
        attributes={},
    )

    _drive_state_change(hass, old_state, new_state)

    assert "media_player.example" not in rt.playback_sessions
    assert any(
        "play sync" in name for name, _coro in entry.background_tasks
    )

    _drive_background_tasks(entry)
    assert client.calls == [
        {
            "item_id": "abc123",
            "position_ticks": 30.0 * 10_000_000,
            "is_paused": True,
            "device_id": "media_player.example",
        }
    ]


def test_completing_idle_does_not_double_write(tmp_path: Path) -> None:
    """D3: a completing playing->idle transition routes to the completion
    path, not the final-write path — no play-sync task is scheduled."""

    client = RecordingPlayingClient()
    rt = runtime_with_client(client)
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=100.0,
        accumulated_playing_seconds=100.0,
    )
    hass = FakeHass(tmp_path)
    entry = SpyBackgroundEntry("entry", {})

    async_setup_queue_advancement(hass, entry, rt)

    old_state, new_state = media_states()

    _drive_state_change(hass, old_state, new_state)

    # No play-sync task on the completion path.
    assert not any(
        "play sync" in name for name, _coro in entry.background_tasks
    )


# ---------------------------------------------------------------------------
# D2 (stop-completion plan 2026-12-26): a manual stop/discard at >= 95%
# marks the episode complete and advances the resume pointer -- without
# advancing playback (no queue advance, no play_media, no notification).
# ---------------------------------------------------------------------------

_SERIES_EPISODE = {
    "Id": "abc123",
    "Type": "Episode",
    "SeriesId": "series456",
    "ParentIndexNumber": 1,
    "IndexNumber": 3,
}


def _series_store():
    class _FakeBackend:
        def __init__(self) -> None:
            self.data: dict[str, Any] = {}

        async def async_load(self) -> dict[str, Any] | None:
            return self.data

        async def async_save(self, data: Mapping[str, Any]) -> None:
            self.data = dict(data)

    from custom_components.jellyfin_assist.series_tracking_store import (
        SeriesTrackingStore,
    )

    backend = _FakeBackend()
    store = SeriesTrackingStore(backend, storage_key="jma.se...test")
    return backend, store


def _series_client(item: dict[str, Any]):
    class _Client:
        def __init__(self) -> None:
            self.post_calls: list[dict[str, Any]] = []

        async def async_get_item(self, user_id: str, item_id: str) -> dict[str, Any]:
            if item_id == "abc123":
                return dict(item)
            raise AssertionError(f"unexpected item lookup: {item_id}")

        async def async_post_playing_items(self, **kwargs: Any) -> None:
            self.post_calls.append(kwargs)

    return _Client()


def _runtime_with_series(store: Any, client: Any, *, queue_client: Any) -> Any:
    rt = runtime(queue_client)
    rt.user_id = "user123"
    rt.series_tracking_store = store
    rt.client = client
    return rt


class _StopForbiddenQueueClient:
    """Queue client that fails loudly if a stop branch touches it."""

    async def async_get(self, player: str) -> dict[str, Any]:
        raise AssertionError("stop branch must not read the queue")

    async def async_next(self, player: str) -> dict[str, Any]:
        raise AssertionError("stop branch must not advance the queue")


def _forbid_play_item(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("stop branch must not start playback")


def _stop_states(old: str, new: str, *, new_at: datetime) -> tuple[Any, Any]:
    old_state = SimpleNamespace(
        entity_id="media_player.example",
        state=old,
        last_changed=datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc),
        attributes={},
    )
    new_state = SimpleNamespace(
        entity_id="media_player.example",
        state=new,
        last_changed=new_at,
        attributes={},
    )
    return old_state, new_state


def test_stop_off_at_threshold_marks_episode_complete(tmp_path: Path, monkeypatch: Any) -> None:
    """D2: playing->off at 97% marks the episode complete and advances the
    resume pointer; playback is never advanced and the session is discarded."""

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.advancement.async_play_item",
        _forbid_play_item,
    )
    _backend, store = _series_store()
    client = _series_client(_SERIES_EPISODE)
    rt = _runtime_with_series(store, client, queue_client=_StopForbiddenQueueClient())
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=100.0,
        accumulated_playing_seconds=30.0,
    )
    hass = FakeHass(tmp_path)
    entry = SpyBackgroundEntry("entry", {})

    async_setup_queue_advancement(hass, entry, rt)

    # The 67s transition delta folds in: 30 + 67 = 97s = 97% of 100s.
    old_state, new_state = _stop_states(
        "playing", "off", new_at=datetime(2026, 8, 8, 12, 1, 7, tzinfo=timezone.utc)
    )

    _drive_state_change(hass, old_state, new_state)

    # Session discarded on off, exactly as before.
    assert "media_player.example" not in rt.playback_sessions

    _drive_background_tasks(entry)

    assert store.completed_ids("user123", "series456") == frozenset({"abc123"})
    assert store.pointer("user123", "series456") == "abc123"
    # No auto-advance: no queue read/advance (forbidden client), no play_media
    # (forbidden monkeypatch), no notification, and the >=95% position write
    # stays skipped as before.
    assert client.post_calls == []
    assert hass.services.calls == []


def test_stop_idle_after_pause_at_threshold_marks_episode_complete(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """D2: paused->idle at 96% marks the episode complete (the segment was
    folded at playing->paused); playback is never advanced."""

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.advancement.async_play_item",
        _forbid_play_item,
    )
    _backend, store = _series_store()
    client = _series_client(_SERIES_EPISODE)
    rt = _runtime_with_series(store, client, queue_client=_StopForbiddenQueueClient())
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=100.0,
        accumulated_playing_seconds=96.0,
    )
    hass = FakeHass(tmp_path)
    entry = SpyBackgroundEntry("entry", {})

    async_setup_queue_advancement(hass, entry, rt)

    old_state, new_state = _stop_states(
        "paused", "idle", new_at=datetime(2026, 8, 8, 12, 0, 30, tzinfo=timezone.utc)
    )

    _drive_state_change(hass, old_state, new_state)

    assert "media_player.example" not in rt.playback_sessions

    _drive_background_tasks(entry)

    assert store.completed_ids("user123", "series456") == frozenset({"abc123"})
    assert store.pointer("user123", "series456") == "abc123"
    assert client.post_calls == []
    assert hass.services.calls == []


def test_stop_off_below_threshold_does_not_mark_episode(tmp_path: Path, monkeypatch: Any) -> None:
    """D2: a stop at 90% (below the threshold) marks nothing; the position
    write and its pointer advance stay exactly as before."""

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.advancement.async_play_item",
        _forbid_play_item,
    )
    _backend, store = _series_store()
    client = _series_client(_SERIES_EPISODE)
    rt = _runtime_with_series(store, client, queue_client=_StopForbiddenQueueClient())
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=100.0,
        accumulated_playing_seconds=30.0,
    )
    hass = FakeHass(tmp_path)
    entry = SpyBackgroundEntry("entry", {})

    async_setup_queue_advancement(hass, entry, rt)

    # The 60s transition delta folds in: 30 + 60 = 90s = 90% of 100s.
    old_state, new_state = _stop_states(
        "playing", "off", new_at=datetime(2026, 8, 8, 12, 1, 0, tzinfo=timezone.utc)
    )

    _drive_state_change(hass, old_state, new_state)

    assert "media_player.example" not in rt.playback_sessions

    _drive_background_tasks(entry)

    # Below threshold: no completion marking and no stop-completion task.
    assert store.completed_ids("user123", "series456") == frozenset()
    assert not any(
        "stop completion" in name for name, _coro in entry.background_tasks
    )
    # The existing position write (90s) is unchanged...
    assert [call["position_ticks"] for call in client.post_calls] == [
        90 * 10_000_000
    ]
    # ...and the existing write-path pointer advance still applies.
    assert store.pointer("user123", "series456") == "abc123"
    assert hass.services.calls == []


def test_repeat_stop_transition_keeps_store_unchanged(tmp_path: Path, monkeypatch: Any) -> None:
    """D2: repeating the stop transition is idempotent -- the completion set
    is a set-add and the pointer only max-advances."""

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.advancement.async_play_item",
        _forbid_play_item,
    )
    _backend, store = _series_store()
    client = _series_client(_SERIES_EPISODE)
    rt = _runtime_with_series(store, client, queue_client=_StopForbiddenQueueClient())
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=100.0,
        accumulated_playing_seconds=30.0,
    )
    hass = FakeHass(tmp_path)
    entry = SpyBackgroundEntry("entry", {})

    async_setup_queue_advancement(hass, entry, rt)

    old_state, new_state = _stop_states(
        "playing", "off", new_at=datetime(2026, 8, 8, 12, 1, 7, tzinfo=timezone.utc)
    )

    _drive_state_change(hass, old_state, new_state)
    _drive_background_tasks(entry)

    completed_after_first = store.completed_ids("user123", "series456")
    pointer_after_first = store.pointer("user123", "series456")
    assert completed_after_first == frozenset({"abc123"})
    assert pointer_after_first == "abc123"

    # Repeat the identical stop transition on a fresh equivalent session.
    scheduled_before = len(entry.background_tasks)
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=100.0,
        accumulated_playing_seconds=30.0,
    )
    _drive_state_change(hass, old_state, new_state)
    for _name, coro in entry.background_tasks[scheduled_before:]:
        run(coro)

    assert store.completed_ids("user123", "series456") == completed_after_first
    assert store.pointer("user123", "series456") == pointer_after_first


# ---------------------------------------------------------------------------
# Review corrections (2026-12-26): unavailable/stop-completion regression
# tests, finite unrounded 95% threshold behavior, success debug log.
# ---------------------------------------------------------------------------


def test_stop_unavailable_at_threshold_marks_episode_complete(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Review correction (a): playing->unavailable at 97% marks the episode
    complete and advances the resume pointer, like the off transition."""

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.advancement.async_play_item",
        _forbid_play_item,
    )
    _backend, store = _series_store()
    client = _series_client(_SERIES_EPISODE)
    rt = _runtime_with_series(store, client, queue_client=_StopForbiddenQueueClient())
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=100.0,
        accumulated_playing_seconds=30.0,
    )
    hass = FakeHass(tmp_path)
    entry = SpyBackgroundEntry("entry", {})

    async_setup_queue_advancement(hass, entry, rt)

    # The 67s transition delta folds in: 30 + 67 = 97s = 97% of 100s.
    old_state, new_state = _stop_states(
        "playing", "unavailable", new_at=datetime(2026, 8, 8, 12, 1, 7, tzinfo=timezone.utc)
    )

    _drive_state_change(hass, old_state, new_state)

    assert "media_player.example" not in rt.playback_sessions

    _drive_background_tasks(entry)

    assert store.completed_ids("user123", "series456") == frozenset({"abc123"})
    assert store.pointer("user123", "series456") == "abc123"
    assert client.post_calls == []
    assert hass.services.calls == []


def test_stop_completion_persists_after_store_reload(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Review correction (b): completion + pointer survive a series-tracking
    store reload from disk (JSON round-trip through a file-backed backend)."""
    import json

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.advancement.async_play_item",
        _forbid_play_item,
    )

    class _FileBackend:
        def __init__(self, path: Path) -> None:
            self.path = path

        async def async_load(self) -> dict[str, Any] | None:
            if not self.path.exists():
                return None
            return json.loads(self.path.read_text(encoding="utf-8"))

        async def async_save(self, data: Mapping[str, Any]) -> None:
            self.path.write_text(json.dumps(dict(data)), encoding="utf-8")

    from custom_components.jellyfin_assist.series_tracking_store import (
        SeriesTrackingStore,
    )

    path = tmp_path / "series-tracking.json"
    store = SeriesTrackingStore(_FileBackend(path), storage_key="jma.se...test")
    client = _series_client(_SERIES_EPISODE)
    rt = _runtime_with_series(store, client, queue_client=_StopForbiddenQueueClient())
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=100.0,
        accumulated_playing_seconds=30.0,
    )
    hass = FakeHass(tmp_path)
    entry = SpyBackgroundEntry("entry", {})

    async_setup_queue_advancement(hass, entry, rt)

    old_state, new_state = _stop_states(
        "playing", "off", new_at=datetime(2026, 8, 8, 12, 1, 7, tzinfo=timezone.utc)
    )

    _drive_state_change(hass, old_state, new_state)
    _drive_background_tasks(entry)

    assert path.exists()  # the stop-completion wrote through to disk

    # Simulate an HA restart: a fresh store over the same file reloads it.
    reloaded = SeriesTrackingStore(_FileBackend(path), storage_key="jma.se...test")
    run(reloaded.async_load())
    assert reloaded.completed_ids("user123", "series456") == frozenset({"abc123"})
    assert reloaded.pointer("user123", "series456") == "abc123"


class _AutoAdvanceCountingQueueClient:
    """Counting queue client: the stop branch must never touch the queue."""

    def __init__(self) -> None:
        self.get_calls = 0
        self.next_calls = 0

    async def async_get(self, player: str) -> dict[str, Any]:
        self.get_calls += 1
        return {"status": 200, "content": {"success": True, "current": {"id": "abc123"}}}

    async def async_next(self, player: str) -> dict[str, Any]:
        self.next_calls += 1
        return {"status": 200, "content": {"success": True}}


def test_manual_stop_at_threshold_never_auto_advances(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Review correction (c): a manual stop at >=95% marks completion but
    never auto-advances -- no queue read/advance, no notification, no
    ``media_stop`` (zero service calls)."""

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.advancement.async_play_item",
        _forbid_play_item,
    )
    _backend, store = _series_store()
    client = _series_client(_SERIES_EPISODE)
    queue = _AutoAdvanceCountingQueueClient()
    rt = _runtime_with_series(store, client, queue_client=queue)
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=100.0,
        accumulated_playing_seconds=30.0,
    )
    hass = FakeHass(tmp_path)
    entry = SpyBackgroundEntry("entry", {})

    async_setup_queue_advancement(hass, entry, rt)

    old_state, new_state = _stop_states(
        "playing", "off", new_at=datetime(2026, 8, 8, 12, 1, 7, tzinfo=timezone.utc)
    )

    _drive_state_change(hass, old_state, new_state)
    _drive_background_tasks(entry)

    # The completion itself is marked (the D2 feature still works)...
    assert store.completed_ids("user123", "series456") == frozenset({"abc123"})
    # ...but nothing advanced playback: the queue was never read or advanced,
    # and no service call fired (no persistent_notification, no media_stop).
    assert queue.get_calls == 0
    assert queue.next_calls == 0
    assert hass.services.calls == []


def test_stop_just_below_rounded_threshold_does_not_mark_episode(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Review correction: 94.999% rounds to 95.0 at two decimals but stays
    below the finite unrounded threshold -- completion must NOT be marked."""

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.advancement.async_play_item",
        _forbid_play_item,
    )
    _backend, store = _series_store()
    client = _series_client(_SERIES_EPISODE)
    rt = _runtime_with_series(store, client, queue_client=_StopForbiddenQueueClient())
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=100.0,
        accumulated_playing_seconds=30.0,
    )
    hass = FakeHass(tmp_path)
    entry = SpyBackgroundEntry("entry", {})

    async_setup_queue_advancement(hass, entry, rt)

    completed_before = store.completed_ids("user123", "series456")

    # 30 + 64.999 = 94.999s = 94.999% of 100s -- below 95 unrounded.
    old_state, new_state = _stop_states(
        "playing", "off", new_at=datetime(2026, 8, 8, 12, 1, 4, 999000, tzinfo=timezone.utc)
    )

    scheduled_before = len(entry.background_tasks)
    _drive_state_change(hass, old_state, new_state)

    stop_tasks = [
        name
        for name, _coro in entry.background_tasks[scheduled_before:]
        if "stop completion" in name
    ]
    assert stop_tasks == []

    for _name, coro in entry.background_tasks[scheduled_before:]:
        run(coro)

    # The episode must NOT be marked complete. (The resume pointer may still
    # move via the BR4 genuine-progress path on the <95% position write;
    # that is separate from stop completion.)
    assert store.completed_ids("user123", "series456") == completed_before


def test_session_playback_percent_rejects_non_finite() -> None:
    """Review correction: a non-finite ratio degrades to 0.0, never nan,
    so the completion-threshold comparison stays well-defined."""

    session = {
        "duration_seconds": float("inf"),
        "accumulated_playing_seconds": float("inf"),
    }
    assert _session_playback_percent(session) == 0.0


def test_completion_estimate_rejects_non_finite() -> None:
    """Review correction: same finite guarantee for the metadata-based
    completion estimate consumed by the >=95% gate."""

    old_state = SimpleNamespace(
        entity_id="media_player.example",
        state="playing",
        last_changed=datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc),
        attributes={
            "media_position": float("inf"),
            "media_duration": float("inf"),
        },
    )
    new_state = SimpleNamespace(
        entity_id="media_player.example",
        state="idle",
        last_changed=datetime(2026, 8, 8, 12, 1, 0, tzinfo=timezone.utc),
        attributes={},
    )
    assert _estimate_playback_percent(old_state, new_state) == 0.0


def test_stop_completion_success_logs_player_item_series(
    tmp_path: Path, monkeypatch: Any, caplog: Any
) -> None:
    """Review correction: a successful stop-completion logs a debug line
    naming the player, item and series (style: ``Series tracking: ...``)."""
    import logging

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.advancement.async_play_item",
        _forbid_play_item,
    )
    _backend, store = _series_store()
    client = _series_client(_SERIES_EPISODE)
    rt = _runtime_with_series(store, client, queue_client=_StopForbiddenQueueClient())
    rt.playback_sessions["media_player.example"] = _session(
        duration_seconds=100.0,
        accumulated_playing_seconds=30.0,
    )
    hass = FakeHass(tmp_path)
    entry = SpyBackgroundEntry("entry", {})

    async_setup_queue_advancement(hass, entry, rt)

    old_state, new_state = _stop_states(
        "playing", "off", new_at=datetime(2026, 8, 8, 12, 1, 7, tzinfo=timezone.utc)
    )

    with caplog.at_level(
        logging.DEBUG, logger="custom_components.jellyfin_assist.advancement"
    ):
        _drive_state_change(hass, old_state, new_state)
        _drive_background_tasks(entry)

    assert store.completed_ids("user123", "series456") == frozenset({"abc123"})
    assert "marked episode abc123 complete in series series456" in caplog.text
    assert "player media_player.example" in caplog.text


def _album_store():
    class _FakeBackend:
        def __init__(self) -> None:
            self.data: dict[str, Any] = {
                "schema_version": 1,
                "albums": {},
            }

        async def async_load(self) -> dict[str, Any] | None:
            return self.data

        async def async_save(self, data: Mapping[str, Any]) -> None:
            self.data = dict(data)

    from custom_components.jellyfin_assist.album_tracking_store import (
        AlbumTrackingStore,
    )

    backend = _FakeBackend()
    store = AlbumTrackingStore(backend, storage_key="jma.album-tracking.test")
    return backend, store


def _album_client(item: dict[str, Any]):
    class _Client:
        async def async_get_item(self, user_id: str, item_id: str) -> dict[str, Any]:
            if item_id == "abc123":
                return dict(item)
            raise AssertionError(f"unexpected item lookup: {item_id}")

        async def async_post_playing_items(self, **_: Any) -> None:
            raise AssertionError("not used")

    return _Client()


def _runtime_with_album(
    store: Any,
    client: Any,
    *,
    queue_client: Any,
) -> Any:
    rt = runtime(queue_client)
    rt.user_id = "user123"
    rt.album_tracking_store = store
    rt.client = client
    return rt


async def _noop_play(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return {"success": True, "status": "playing"}


def test_album_song_marked_at_ninety_five_percent(tmp_path: Path, monkeypatch: Any) -> None:
    """D2: confirmed completion at the 95% threshold marks the song complete."""

    class QueueClient:
        async def async_get(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {"success": True, "current": {"id": "abc123", "name": "Song"}},
                "headers": {},
            }

        async def async_next(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {"success": True, "current": None, "upcoming_count": 0},
                "headers": {},
            }

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.advancement.async_play_item",
        _noop_play,
    )
    _backend, store = _album_store()
    client = _album_client({"Id": "abc123", "Type": "Audio", "AlbumId": "album456"})
    rt = _runtime_with_album(store, client, queue_client=QueueClient())
    hass = FakeHass(tmp_path)

    old_state, new_state = media_states(position=95, duration=100)

    run(
        _async_process_completion(
            hass,
            rt,
            player="media_player.example",
            old_state=old_state,
            new_state=new_state,
        )
    )

    assert "abc123" in store.completed_ids("user123", "album456")


def test_album_song_marked_at_natural_end(tmp_path: Path, monkeypatch: Any) -> None:
    """D2: a song that plays to its natural end (100%) marks complete."""

    class QueueClient:
        async def async_get(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {"success": True, "current": {"id": "abc123", "name": "Song"}},
                "headers": {},
            }

        async def async_next(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {"success": True, "current": None, "upcoming_count": 0},
                "headers": {},
            }

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.advancement.async_play_item",
        _noop_play,
    )
    _backend, store = _album_store()
    client = _album_client({"Id": "abc123", "Type": "Audio", "AlbumId": "album456"})
    rt = _runtime_with_album(store, client, queue_client=QueueClient())
    hass = FakeHass(tmp_path)

    old_state, new_state = media_states(position=100, duration=100)

    run(
        _async_process_completion(
            hass,
            rt,
            player="media_player.example",
            old_state=old_state,
            new_state=new_state,
        )
    )

    assert "abc123" in store.completed_ids("user123", "album456")


def test_album_song_not_marked_on_skip(tmp_path: Path) -> None:
    """D2: a skipped stop (under the threshold) must not mark the song."""

    class QueueClient:
        async def async_get(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {"success": True, "current": {"id": "abc123", "name": "Song"}},
                "headers": {},
            }

        async def async_next(self, player: str) -> dict[str, Any]:
            raise AssertionError("must not advance")

    _backend, store = _album_store()
    client = _album_client({"Id": "abc123", "Type": "Audio", "AlbumId": "album456"})
    rt = _runtime_with_album(store, client, queue_client=QueueClient())
    hass = FakeHass(tmp_path)

    old_state, new_state = media_states(position=20, duration=100)
    new_state.last_changed = old_state.last_changed + timedelta(seconds=25)

    run(
        _async_process_completion(
            hass,
            rt,
            player="media_player.example",
            old_state=old_state,
            new_state=new_state,
        )
    )

    assert "abc123" not in store.completed_ids("user123", "album456")
    assert rt.last_queue_advancement["status"] == "completion_rejected"


def test_non_album_audio_not_marked(tmp_path: Path, monkeypatch: Any) -> None:
    """D2: confirmed completion of a non-album member must not mark."""

    class QueueClient:
        async def async_get(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {"success": True, "current": {"id": "abc123", "name": "Movie"}},
                "headers": {},
            }

        async def async_next(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {"success": True, "current": None, "upcoming_count": 0},
                "headers": {},
            }

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.advancement.async_play_item",
        _noop_play,
    )
    _backend, store = _album_store()
    client = _album_client({"Id": "abc123", "Type": "Movie", "AlbumId": ""})
    rt = _runtime_with_album(store, client, queue_client=QueueClient())
    hass = FakeHass(tmp_path)

    old_state, new_state = media_states(position=95, duration=100)

    run(
        _async_process_completion(
            hass,
            rt,
            player="media_player.example",
            old_state=old_state,
            new_state=new_state,
        )
    )

    assert "abc123" not in store.completed_ids("user123", "album456")


# ---------------------------------------------------------------------------
# Q6: repeat_queue wrap-around resets playlist tracking
# ---------------------------------------------------------------------------

def _playlist_store(completed: set[str] | None = None):
    from custom_components.jellyfin_assist.playlist_tracking_store import (
        PlaylistTrackingStore,
    )

    class _FakeBackend:
        def __init__(self) -> None:
            self.data: dict[str, Any] = {
                "schema_version": 1,
                "playlists": {},
            }
            if completed:
                self.data["playlists"] = {
                    "playlist123": {"user123": {"completed_song_ids": list(completed), "updated_at": 1.0}},
                }

        async def async_load(self) -> dict[str, Any] | None:
            return self.data

        async def async_save(self, data: Mapping[str, Any]) -> None:
            self.data = dict(data)

    backend = _FakeBackend()
    store = PlaylistTrackingStore(backend, storage_key="jma.playlist-tracking.test")
    return backend, store


def _playlist_client(item: dict[str, Any]):
    """A client that resolves an audio item with NO AlbumId → album path is a no-op.

    This keeps the album flow byte-for-byte unchanged (album store absent +
    no AlbumId), isolating the Q6 playlist reset behaviour.
    """

    class _Client:
        async def async_get_item(self, user_id: str, item_id: str) -> dict[str, Any]:
            if item_id == "abc123":
                return dict(item)
            raise AssertionError(f"unexpected item lookup: {item_id}")

        async def async_get_items(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {"Items": []}

        async def async_post_playing_items(self, **_: Any) -> None:
            raise AssertionError("not used")

    return _Client()


def test_playlist_wrap_resets_tracking_on_repeat_queue(tmp_path: Path, monkeypatch: Any) -> None:
    """Q6: a confirmed completion at a repeat_queue wrap resets the playlist store."""

    class QueueClient:
        async def async_get(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {"success": True, "current": {"id": "abc123", "name": "Song"}, "repeat_queue": True},
                "headers": {},
            }

        async def async_next(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {"success": True, "current": None, "upcoming_count": 0},
                "headers": {},
            }

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.advancement.async_play_item",
        _noop_play,
    )
    _backend, pstore = _playlist_store(completed={"abc123"})
    # A playlist queue is loaded: this is the playlist flow, not an album.
    rt = runtime(QueueClient())
    rt.user_id = "user123"
    rt.album_tracking_store = None
    rt.client = _playlist_client({"Id": "abc123", "Type": "Audio"})
    rt.queued_playlist_id = "playlist123"
    rt.playlist_tracking_store = pstore
    hass = FakeHass(tmp_path)

    old_state, new_state = media_states(position=95, duration=100)

    run(
        _async_process_completion(
            hass,
            rt,
            player="media_player.example",
            old_state=old_state,
            new_state=new_state,
        )
    )

    # The completion marked the track, then the repeat-wrap reset cleared it,
    # so the store is back to empty for the second pass.
    assert pstore.completed_ids("user123", "playlist123") == frozenset()


def test_playlist_no_reset_without_repeat_queue(tmp_path: Path, monkeypatch: Any) -> None:
    """Q6: without repeat_queue, a confirmed completion does NOT reset the store."""

    class QueueClient:
        async def async_get(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {"success": True, "current": {"id": "abc123", "name": "Song"}, "repeat_queue": False},
                "headers": {},
            }

        async def async_next(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {"success": True, "current": None, "upcoming_count": 0},
                "headers": {},
            }

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.advancement.async_play_item",
        _noop_play,
    )
    _backend, pstore = _playlist_store()
    rt = runtime(QueueClient())
    rt.user_id = "user123"
    rt.album_tracking_store = None
    rt.client = _playlist_client({"Id": "abc123", "Type": "Audio"})
    rt.queued_playlist_id = "playlist123"
    rt.playlist_tracking_store = pstore
    hass = FakeHass(tmp_path)

    old_state, new_state = media_states(position=95, duration=100)

    run(
        _async_process_completion(
            hass,
            rt,
            player="media_player.example",
            old_state=old_state,
            new_state=new_state,
        )
    )

    # The confirmed completion marks the track; no wrap reset, so it stays.
    assert "abc123" in pstore.completed_ids("user123", "playlist123")


def test_playlist_no_reset_when_no_playlist_queued(tmp_path: Path, monkeypatch: Any) -> None:
    """Q6: the album/native-queue path (no queued playlist) never resets the store."""

    class QueueClient:
        async def async_get(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {"success": True, "current": {"id": "abc123", "name": "Song"}, "repeat_queue": True},
                "headers": {},
            }

        async def async_next(self, player: str) -> dict[str, Any]:
            return {
                "status": 200,
                "content": {"success": True, "current": None, "upcoming_count": 0},
                "headers": {},
            }

    monkeypatch.setattr(
        "custom_components.jellyfin_assist.advancement.async_play_item",
        _noop_play,
    )
    _backend, pstore = _playlist_store()
    rt = runtime(QueueClient())
    rt.user_id = "user123"
    rt.album_tracking_store = None
    rt.client = _playlist_client({"Id": "abc123", "Type": "Audio"})
    # No playlist queued → the Q6 reset branch is inert (album/native path).
    rt.queued_playlist_id = None
    rt.playlist_tracking_store = pstore
    hass = FakeHass(tmp_path)

    old_state, new_state = media_states(position=95, duration=100)

    run(
        _async_process_completion(
            hass,
            rt,
            player="media_player.example",
            old_state=old_state,
            new_state=new_state,
        )
    )

    # With no queued playlist, the mark never fires either (the hook is a
    # silent no-op), so the store stays empty and untouched.
    assert pstore.completed_ids("user123", "playlist123") == frozenset()
