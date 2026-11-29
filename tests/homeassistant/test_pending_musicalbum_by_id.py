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


# ---------------------------------------------------------------------------
# F6 — 8-scenario failure-mode matrix
# ---------------------------------------------------------------------------
# Each scenario drives a distinct album-by-ID failure branch and asserts the
# ACTUAL queue/playback service calls AND the album-tracking store state,
# not merely the returned plan.  These are real guards: each one is RED on
# pre-fix code (see the finding it protects, noted per-test).


class _RecordingAction:
    """``_action`` fake that records every service call and can be told to
    fail a specific service.  Lets the matrix assert on the real call
    sequence (queue add / clear / prepare / play) rather than the plan."""

    def __init__(self, play: Any, album_tracks: Any, *, track_status: int = 200, fail_service: str | None = None, fail_status: int = 500) -> None:
        self.calls: list[str] = []
        self.play = play
        self.album_tracks = album_tracks
        self.track_status = track_status
        self.fail_service = fail_service
        self.fail_status = fail_status

    async def __call__(
        self,
        hass: Any,
        runtime: Any,
        service: str,
        data: Any,
        *,
        context: Any = None,
    ) -> dict[str, Any]:
        self.calls.append(service)
        if service == SERVICE_GET_ALBUM_TRACKS:
            if self.fail_service == SERVICE_GET_ALBUM_TRACKS:
                return {"status": self.fail_status, "content": {}}
            return {"status": self.track_status, "content": {"Items": list(self.album_tracks)}}
        if service == SERVICE_QUEUE_CLEAR:
            return {"status": 200, "content": {"success": True}}
        if service == SERVICE_QUEUE_ADD:
            return {"status": 200, "content": {"success": True}}
        raise AssertionError(f"Unexpected service call: {service!r}")


def _make_album_store() -> Any:
    """A real ``AlbumTrackingStore`` with a recording backend."""
    from custom_components.jellyfin_assist.album_tracking_store import AlbumTrackingStore

    saves: list[Any] = []

    class _Backend:
        async def async_load(self) -> Any:
            return None

        async def async_save(self, data: Any) -> None:
            saves.append(data)

    return AlbumTrackingStore(_Backend(), storage_key="jma_album_tracking"), saves


def _seed_completed(store: Any, user_id: str, album_id: str, song_ids: list[str]) -> None:
    """Pre-seed a completed-song set directly in the store payload."""
    entry = store._entry(user_id, album_id)
    entry["completed_song_ids"] = list(song_ids)
    entry["updated_at"] = 0.0


class TestPendingMusicAlbumFailureMatrix:
    """F6: full 8-scenario failure-mode matrix for the pending by-ID album
    path. Each scenario asserts real service-call sequences and the
    album-tracking-store state, so it is RED on pre-fix code."""

    # Scenario 1 — album lookup transport failure (F2/F3: structured
    # AlbumLookupError, explicit operation + media_player; F1: a failed
    # lookup must NOT wipe completion progress).
    def test_s1_album_lookup_failed_no_playback_no_reset(self) -> None:
        runtime = _make_runtime()
        store, _saves = _make_album_store()
        runtime.album_tracking_store = store
        _seed_completed(store, runtime.user_id, _ALBUM_B_ID, ["b-t1", "b-t2"])
        hass = _make_fake_hass()
        _seed_pending_selection(runtime, operation="play")
        runtime.client.async_get_item = AsyncMock(return_value=_album_b_native_item())
        action = _RecordingAction(None, _ALBUM_B_TRACKS, track_status=404)

        with patch(
            "custom_components.jellyfin_assist.orchestration._action",
            new=action,
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
            new=AsyncMock(side_effect=AssertionError("prepare must not run")),
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_play_item",
            new=AsyncMock(side_effect=AssertionError("play must not run")),
        ):
            result = run(async_play_pending_media(hass, runtime, selection=2))

        assert result["success"] is False
        assert result["status"] == "album_lookup_failed"
        assert "no playable" not in result["message"]  # F2: not "empty"
        # F3: explicit operation + media_player carried into the result.
        assert result["operation"] == "play"
        assert result["media_player"] == _PLAYER
        assert result["jellyfin_id"] == _ALBUM_B_ID
        # F1: a failed lookup must preserve completion progress.
        assert store.completed_ids(runtime.user_id, _ALBUM_B_ID) == {"b-t1", "b-t2"}
        # No playback, no queue mutation, no pending-release.
        assert SERVICE_QUEUE_CLEAR not in action.calls
        assert SERVICE_QUEUE_ADD not in action.calls
        assert runtime.pending_selection is not None
        assert "album_id" not in result.get("playback_plan", {})

    # Scenario 2 — album resolves but has no playable tracks (F2: structured
    # LookupError -> album_empty, distinct from lookup_failed; F1: an empty
    # album must NOT wipe completion progress).
    def test_s2_album_empty_distinct_from_lookup_failed(self) -> None:
        runtime = _make_runtime()
        store, _saves = _make_album_store()
        runtime.album_tracking_store = store
        _seed_completed(store, runtime.user_id, _ALBUM_B_ID, ["b-t1", "b-t2"])
        hass = _make_fake_hass()
        _seed_pending_selection(runtime, operation="play")
        runtime.client.async_get_item = AsyncMock(return_value=_album_b_native_item())
        action = _RecordingAction(None, [], track_status=200)

        with patch(
            "custom_components.jellyfin_assist.orchestration._action",
            new=action,
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
            new=AsyncMock(side_effect=AssertionError("prepare must not run")),
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_play_item",
            new=AsyncMock(side_effect=AssertionError("play must not run")),
        ):
            result = run(async_play_pending_media(hass, runtime, selection=2))

        assert result["success"] is False
        assert result["status"] == "album_empty"  # F2: the empty branch, not lookup_failed
        assert result["operation"] == "play"
        assert result["media_player"] == _PLAYER
        # F1: an empty album must preserve completion progress.
        assert store.completed_ids(runtime.user_id, _ALBUM_B_ID) == {"b-t1", "b-t2"}
        assert SERVICE_QUEUE_CLEAR not in action.calls
        assert SERVICE_QUEUE_ADD not in action.calls
        assert runtime.pending_selection is not None

    # Scenario 3 — repeat/session prepare fails before any queue touch.
    def test_s3_repeat_reset_failed_no_queue_touch(self) -> None:
        runtime = _make_runtime()
        hass = _make_fake_hass()
        _seed_pending_selection(runtime, operation="play")
        runtime.client.async_get_item = AsyncMock(return_value=_album_b_native_item())
        action = _RecordingAction(None, _ALBUM_B_TRACKS, track_status=200)

        with patch(
            "custom_components.jellyfin_assist.orchestration._action",
            new=action,
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
            new=AsyncMock(return_value={"success": False}),
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_play_item",
            new=AsyncMock(side_effect=AssertionError("play must not run")),
        ):
            result = run(async_play_pending_media(hass, runtime, selection=2))

        assert result["success"] is False
        assert result["status"] == "repeat_reset_failed"
        # Prepare failed, so the queue was never cleared or added.
        assert SERVICE_QUEUE_CLEAR not in action.calls
        assert SERVICE_QUEUE_ADD not in action.calls
        assert runtime.pending_selection is not None

    # Scenario 4 — queue clear fails after prepare succeeds.
    def test_s4_queue_clear_failed_no_play(self) -> None:
        runtime = _make_runtime()
        hass = _make_fake_hass()
        _seed_pending_selection(runtime, operation="play")
        runtime.client.async_get_item = AsyncMock(return_value=_album_b_native_item())

        class _FailClear(_RecordingAction):
            async def __call__(self, hass, runtime, service, data, *, context=None):
                if service == SERVICE_QUEUE_CLEAR:
                    self.calls.append(service)
                    return {"status": 500, "content": {}}
                return await super().__call__(hass, runtime, service, data, context=context)

        action = _FailClear(None, _ALBUM_B_TRACKS, track_status=200)

        with patch(
            "custom_components.jellyfin_assist.orchestration._action",
            new=action,
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
            new=AsyncMock(return_value={"success": True}),
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_play_item",
            new=AsyncMock(side_effect=AssertionError("play must not run")),
        ):
            result = run(async_play_pending_media(hass, runtime, selection=2))

        assert result["success"] is False
        assert result["status"] == "queue_clear_failed"
        assert SERVICE_QUEUE_CLEAR in action.calls  # clear was attempted
        assert SERVICE_QUEUE_ADD not in action.calls  # no add after a failed clear
        assert runtime.pending_selection is not None

    # Scenario 5 — a mid-album queue add fails (2nd track).
    def test_s5_queue_add_failed_mid_album(self) -> None:
        runtime = _make_runtime()
        hass = _make_fake_hass()
        _seed_pending_selection(runtime, operation="play")
        runtime.client.async_get_item = AsyncMock(return_value=_album_b_native_item())
        # First add succeeds, second fails.
        add_counts = {"n": 0}

        class _FailSecondAdd(_RecordingAction):
            async def __call__(self, hass, runtime, service, data, *, context=None):
                if service == SERVICE_QUEUE_ADD:
                    add_counts["n"] += 1
                    if add_counts["n"] >= 2:
                        self.calls.append(service)
                        return {"status": 500, "content": {}}
                return await super().__call__(hass, runtime, service, data, context=context)

        action = _FailSecondAdd(None, _ALBUM_B_TRACKS, track_status=200)

        with patch(
            "custom_components.jellyfin_assist.orchestration._action",
            new=action,
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
            new=AsyncMock(return_value={"success": True}),
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_play_item",
            new=AsyncMock(side_effect=AssertionError("play must not run")),
        ):
            result = run(async_play_pending_media(hass, runtime, selection=2))

        assert result["success"] is False
        assert result["status"] == "queue_add_failed"
        # First add succeeded, second failed; no playback issued.
        assert action.calls.count(SERVICE_QUEUE_ADD) == 2
        assert runtime.pending_selection is not None
        assert result["jellyfin_id"] == "b-t2"  # the failing item is reported

    # Scenario 6 — playback fails after a successful queue.
    def test_s6_playback_failed_after_queue_success(self) -> None:
        runtime = _make_runtime()
        hass = _make_fake_hass()
        _seed_pending_selection(runtime, operation="play")
        runtime.client.async_get_item = AsyncMock(return_value=_album_b_native_item())
        action = _RecordingAction(None, _ALBUM_B_TRACKS, track_status=200)

        with patch(
            "custom_components.jellyfin_assist.orchestration._action",
            new=action,
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
            new=AsyncMock(return_value={"success": True}),
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_play_item",
            new=AsyncMock(return_value={"success": False}),
        ):
            result = run(async_play_pending_media(hass, runtime, selection=2))

        assert result["success"] is False
        assert result["status"] == "playback_failed"
        # The full queue was added before the (failed) play.
        assert SERVICE_QUEUE_CLEAR in action.calls
        assert action.calls.count(SERVICE_QUEUE_ADD) == 2
        # Pending is NOT released on a failed play.
        assert runtime.pending_selection is not None

    # Scenario 7 — successful play resets album after plan validation (F1).
    def test_s7_play_success_resets_album_after_validation(self) -> None:
        runtime = _make_runtime()
        store, _saves = _make_album_store()
        runtime.album_tracking_store = store
        _seed_completed(store, runtime.user_id, _ALBUM_B_ID, ["b-t1", "b-t2"])
        assert store.completed_ids(runtime.user_id, _ALBUM_B_ID) == {"b-t1", "b-t2"}
        hass = _make_fake_hass()
        _seed_pending_selection(runtime, operation="play")
        runtime.client.async_get_item = AsyncMock(return_value=_album_b_native_item())
        action = _RecordingAction(None, _ALBUM_B_TRACKS, track_status=200)

        with patch(
            "custom_components.jellyfin_assist.orchestration._action",
            new=action,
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
        # F1: reset happened AFTER plan validation -> completion wiped.
        assert store.completed_ids(runtime.user_id, _ALBUM_B_ID) == frozenset()
        # Pending released on success.
        assert runtime.pending_selection is None

    # Scenario 8 — successful add DOES reset album (D3 reset-on-add
    # preserved EXACTLY as-is; the pending arm passes
    # ``reset_album_tracking=True`` unconditionally).
    def test_s8_add_success_resets_album_preserved_d3(self) -> None:
        runtime = _make_runtime()
        store, _saves = _make_album_store()
        runtime.album_tracking_store = store
        _seed_completed(store, runtime.user_id, _ALBUM_B_ID, ["b-t1", "b-t2"])
        hass = _make_fake_hass()
        _seed_pending_selection(runtime, operation="add")
        runtime.client.async_get_item = AsyncMock(return_value=_album_b_native_item())

        async def fake_add_item(hass, runtime, *, item, media_player):
            assert item["id"] in ("b-t1", "b-t2")
            return {"success": True, "status": "added"}

        action = _RecordingAction(None, _ALBUM_B_TRACKS, track_status=200)

        with patch(
            "custom_components.jellyfin_assist.orchestration._action",
            new=action,
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_queue_add_item",
            new=fake_add_item,
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
            new=AsyncMock(side_effect=AssertionError("prepare must not run for add")),
        ), patch(
            "custom_components.jellyfin_assist.orchestration.async_play_item",
            new=AsyncMock(side_effect=AssertionError("play must not run for add")),
        ):
            result = run(async_play_pending_media(hass, runtime, selection=2))

        assert result["success"] is True
        assert result["status"] == "added"
        # D3: reset-on-add is preserved EXACTLY as-is — completion is wiped
        # even on the add path.
        assert store.completed_ids(runtime.user_id, _ALBUM_B_ID) == frozenset()
        # No clear, no prepare, no play.
        assert SERVICE_QUEUE_CLEAR not in action.calls
        assert runtime.pending_selection is None
