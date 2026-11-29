"""Regression test: pending MusicAlbum selection resolves by ID, never re-searches.

Verifies the by-ID short-circuit path in ``async_play_pending_media``:
- ``selected_id`` is propagated to ``async_resolve_media_intent`` as
  ``album_id`` (no catalog search).
- The resolver's musicalbum arm calls ``SERVICE_GET_ALBUM_TRACKS`` with
  the pending item's ID.
- Playback plan is built from album B (the user-selected, 2002 album),
  not album A.
- ``runtime.pending_selection`` is cleared on success.
- ``operation="add"`` appends only (no ``SERVICE_QUEUE_CLEAR``).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from tests.homeassistant.ha_stubs import FakeHass, install_homeassistant_stubs

install_homeassistant_stubs()

from custom_components.jellyfin_assist.const import (
    SERVICE_GET_ALBUM_TRACKS,
    SERVICE_QUEUE_ADD,
    SERVICE_QUEUE_CLEAR,
    SERVICE_RESOLVE_MEDIA_PLAYER,
    SERVICE_SEARCH,
)
from custom_components.jellyfin_assist import orchestration
from custom_components.jellyfin_assist.orchestration import async_play_pending_media
from custom_components.jellyfin_assist.runtime import JellyfinAssistRuntime


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Helpers / fakes
# ---------------------------------------------------------------------------

_PLAYER = "media_player.test"

_ALBUM_A_ID = "album-1999"
_ALBUM_B_ID = "album-2002"

_ALBUM_A_NAME = "Human Clay"
_ALBUM_B_NAME = "Human Clay (Deluxe)"


def _make_raw_album_track(
    item_id: str,
    name: str,
    *,
    index: int = 1,
    parent_index: int = 1,
) -> dict[str, Any]:
    return {
        "Id": item_id,
        "Name": name,
        "Type": "Audio",
        "Album": "Album",
        "AlbumArtist": "Artist",
        "Artists": ["Artist"],
        "IndexNumber": index,
        "ParentIndexNumber": parent_index,
        "RunTimeTicks": 200_000_000,
    }


# Album B (the selected, 2002 one) tracks.
_ALBUM_B_TRACKS = [
    _make_raw_album_track("b-t1", "B Track 1", index=1),
    _make_raw_album_track("b-t2", "B Track 2", index=2),
]


def _make_runtime(**overrides: Any) -> JellyfinAssistRuntime:
    base: dict[str, Any] = {
        "client": AsyncMock(),
        "catalog_manager": AsyncMock(),
        "connection_info": None,
        "user_id": "user-1",
        "playback_targets": (_PLAYER,),
        "queue_client": AsyncMock(),
        "playback_sessions": {},
        "playback_write_locks": {},
        "pending_selection": None,
        "album_tracking_store": None,
        "playlist_tracking_store": None,
        "queued_playlist_id": None,
        "queue_advancement_targets": (),
        "last_queue_advancement": None,
    }
    base.update(overrides)
    return JellyfinAssistRuntime(**base)


def _make_fake_hass() -> FakeHass:
    return FakeHass(Path("/tmp/test_root"))


def _seed_pending_selection(
    runtime: JellyfinAssistRuntime,
    *,
    operation: str = "play",
    query: str = "human clay",
) -> None:
    """Seed ``runtime.pending_selection`` with two MusicAlbum candidates."""
    runtime.pending_selection = {
        "items": [
            {
                "id": _ALBUM_A_ID,
                "name": _ALBUM_A_NAME,
                "type": "MusicAlbum",
                "artist_name": "Artist",
                "album_artist": "Artist",
                "year": 1999,
            },
            {
                "id": _ALBUM_B_ID,
                "name": _ALBUM_B_NAME,
                "type": "MusicAlbum",
                "artist_name": "Artist",
                "album_artist": "Artist",
                "year": 2002,
            },
        ],
        "media_player": _PLAYER,
        "operation": operation,
        "query": query,
        "intent": "MusicAlbum",
    }


def _album_b_native_item() -> dict[str, Any]:
    return {
        "Id": _ALBUM_B_ID,
        "Name": _ALBUM_B_NAME,
        "Type": "MusicAlbum",
        "AlbumArtist": "Artist",
        "Artists": ["Artist"],
        "ProductionYear": 2002,
        "Album": _ALBUM_B_NAME,
    }


async def _fake_action(
    hass: Any,
    runtime: Any,
    service: str,
    data: Any,
    *,
    context: Any = None,
) -> dict[str, Any]:
    """Fake ``_action``: serve album-B tracks for GET_ALBUM_TRACKS, queue ops."""
    if service == SERVICE_GET_ALBUM_TRACKS:
        # The pending path must call this with album_id == _ALBUM_B_ID.
        assert data["album_id"] == _ALBUM_B_ID, (
            f"Expected album_id={_ALBUM_B_ID!r}, got {data['album_id']!r}"
        )
        return {"status": 200, "content": {"Items": list(_ALBUM_B_TRACKS)}}
    if service == SERVICE_QUEUE_CLEAR:
        return {"status": 200, "content": {"success": True}}
    if service == SERVICE_QUEUE_ADD:
        return {"status": 200, "content": {"success": True}}
    # Any other service (e.g. SERVICE_SEARCH) must NOT be called in the
    # by-ID path. Catch it and fail loudly.
    raise AssertionError(f"Unexpected service call: {service!r} data={data!r}")


# ---------------------------------------------------------------------------
# Play: by-ID resolve, no search, album B tracks, pending cleared
# ---------------------------------------------------------------------------

class TestPendingMusicAlbumPlayById:
    """A pending MusicAlbum selection (operation=play) resolves by
    ``selected_id`` via ``SERVICE_GET_ALBUM_TRACKS`` — no catalog search."""

    def test_selection_resolves_by_id_no_search_album_b_tracks(self) -> None:
        runtime = _make_runtime()
        hass = _make_fake_hass()
        _seed_pending_selection(runtime, operation="play")

        # The native item fetch for the selected album (album B).
        runtime.client.async_get_item = AsyncMock(
            return_value=_album_b_native_item()
        )

        with patch(
            "custom_components.jellyfin_assist.orchestration._action",
            new=_fake_action,
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
            new=AsyncMock(return_value={"success": True}),
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_play_item",
            new=AsyncMock(return_value={"success": True}),
        ):
            result = run(async_play_pending_media(hass, runtime, selection=2))

        assert result["success"] is True
        assert result["status"] == "playing"
        plan = result["playback_plan"]
        assert len(plan) == 2
        # Album B's first track is at the front.
        assert plan[0]["id"] == "b-t1"
        assert plan[1]["id"] == "b-t2"
        # Pending selection is cleared.
        assert runtime.pending_selection is None
        # No re-prompt message.
        assert "Please select a number" not in result["message"]
        # The track-level jellyfin_id is the first queued item.
        assert result["jellyfin_id"] == "b-t1"


# ---------------------------------------------------------------------------
# Add: append-only, no queue clear
# ---------------------------------------------------------------------------

class TestPendingMusicAlbumAddById:
    """A pending MusicAlbum selection (operation=add) appends only — no
    ``SERVICE_QUEUE_CLEAR`` call."""

    def test_add_appends_only_no_clear(self, tmp_path: Path, monkeypatch: Any) -> None:
        runtime = _make_runtime()
        hass = _make_fake_hass()
        _seed_pending_selection(runtime, operation="add")

        runtime.client.async_get_item = AsyncMock(
            return_value=_album_b_native_item()
        )

        clear_called = False

        async def recording_action(
            hass: Any,
            runtime: Any,
            service: str,
            data: Any,
            *,
            context: Any = None,
        ) -> dict[str, Any]:
            nonlocal clear_called
            if service == SERVICE_QUEUE_CLEAR:
                clear_called = True
            return await _fake_action(hass, runtime, service, data, context=context)

        async def fake_add_item(
            hass: Any,
            runtime: Any,
            *,
            item: Any,
            media_player: str,
        ) -> dict[str, Any]:
            nonlocal clear_called
            if clear_called:
                raise AssertionError("SERVICE_QUEUE_CLEAR must not be called for add")
            # Verify the item is from album B.
            assert item["id"] in ("b-t1", "b-t2")
            return {"success": True, "status": "added"}

        monkeypatch.setattr(orchestration, "_action", recording_action)
        monkeypatch.setattr(orchestration, "async_queue_add_item", fake_add_item)

        result = run(async_play_pending_media(hass, runtime, selection=2))

        assert result["success"] is True
        assert result["status"] == "added"
        plan = result["playback_plan"]
        assert len(plan) == 2
        assert plan[0]["id"] == "b-t1"
        # No clear was issued.
        assert not clear_called, "add must not issue SERVICE_QUEUE_CLEAR"
        # Pending selection is cleared.
        assert runtime.pending_selection is None


# ---------------------------------------------------------------------------
# No-search assertion: SERVICE_SEARCH is never called
# ---------------------------------------------------------------------------

class TestPendingMusicAlbumNoSearch:
    """The by-ID path must not issue any catalog search call."""

    def test_no_search_service_called(self) -> None:
        runtime = _make_runtime()
        hass = _make_fake_hass()
        _seed_pending_selection(runtime, operation="play")

        runtime.client.async_get_item = AsyncMock(
            return_value=_album_b_native_item()
        )
        # Also spy on the client's search method.
        runtime.client.async_get_items = AsyncMock(
            side_effect=AssertionError(
                "catalog search must not be called for by-ID resolve"
            )
        )

        with patch(
            "custom_components.jellyfin_assist.orchestration._action",
            new=_fake_action,
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
            new=AsyncMock(return_value={"success": True}),
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_play_item",
            new=AsyncMock(return_value={"success": True}),
        ):
            result = run(async_play_pending_media(hass, runtime, selection=2))

        assert result["success"] is True
        # The client search was never invoked.
        runtime.client.async_get_items.assert_not_called()


# ---------------------------------------------------------------------------
# Exact selected_id propagation
# ---------------------------------------------------------------------------

class TestPendingMusicAlbumSelectedIdPropagation:
    """The resolver receives the pending item's ``selected_id`` as
    ``album_id`` — not a search term."""

    def test_selected_id_passed_as_album_id(self) -> None:
        runtime = _make_runtime()
        hass = _make_fake_hass()
        _seed_pending_selection(runtime, operation="play")

        runtime.client.async_get_item = AsyncMock(
            return_value=_album_b_native_item()
        )

        captured: dict[str, Any] = {}

        async def capturing_action(
            hass: Any,
            runtime: Any,
            service: str,
            data: Any,
            *,
            context: Any = None,
        ) -> dict[str, Any]:
            if service == SERVICE_GET_ALBUM_TRACKS:
                captured["album_id"] = data["album_id"]
            return await _fake_action(hass, runtime, service, data, context=context)

        with patch(
            "custom_components.jellyfin_assist.orchestration._action",
            new=capturing_action,
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
            new=AsyncMock(return_value={"success": True}),
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_play_item",
            new=AsyncMock(return_value={"success": True}),
        ):
            result = run(async_play_pending_media(hass, runtime, selection=2))

        assert result["success"] is True
        # The exact selected_id was propagated to GET_ALBUM_TRACKS.
        assert captured["album_id"] == _ALBUM_B_ID
