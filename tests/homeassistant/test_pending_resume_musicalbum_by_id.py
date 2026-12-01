"""Regression test: pending MusicAlbum resume selection resolves by ID and
resumes (first unplayed track), never re-searches and never resets tracking.

Verifies the resume path in ``async_media_orchestrator`` and
``async_play_pending_media``:

- A resume request that finds multiple albums stores all 5 keys in
  ``runtime.pending_selection`` (``operation="resume"``) with a numbered
  prompt — mirroring the proven play-branch pattern.
- Selecting an album dispatches to ``async_resume_album`` by ``selected_id``
  (no catalog search, no ``async_resolve_media_intent``, no
  ``_async_execute_playback_plan``).
- Resume starts at the first UNPLAYED track (N > 1), not track 1.
- ``runtime.pending_selection`` is cleared on success.
- The album tracking store is NOT reset by the resume path.

The resume dispatch is exercised through the *real* ``async_resume_album``
(spy-wrapped only to capture its ``album_id``), so the first-unplayed and
no-reset assertions observe the genuine store-filtering behavior.
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from tests.homeassistant.ha_stubs import FakeHass, FakeState, install_homeassistant_stubs

install_homeassistant_stubs()

from custom_components.jellyfin_assist.const import (
    SERVICE_GET_ALBUM_TRACKS,
    SERVICE_RESOLVE_MEDIA_PLAYER,
)
from custom_components.jellyfin_assist import orchestration
from custom_components.jellyfin_assist.orchestration import (
    async_media_orchestrator,
    async_play_pending_media,
    async_resume_album,
)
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

# The selected album (B) has 5 tracks; tracks 1-2 are already completed,
# so the resume must start at track 3 (N > 1).
_FIRST_UNPLAYED_TRACK_ID = "b-t3"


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


_ALBUM_B_TRACKS = [
    _make_raw_album_track("b-t1", "B Track 1", index=1),
    _make_raw_album_track("b-t2", "B Track 2", index=2),
    _make_raw_album_track("b-t3", "B Track 3", index=3),
    _make_raw_album_track("b-t4", "B Track 4", index=4),
    _make_raw_album_track("b-t5", "B Track 5", index=5),
]

# Album A (the non-default selection) track set, for by-ID propagation tests.
_ALBUM_A_TRACKS = [
    _make_raw_album_track("a-t1", "A Track 1", index=1),
    _make_raw_album_track("a-t2", "A Track 2", index=2),
]

_ALBUM_TRACKS_BY_ID: dict[str, list[dict[str, Any]]] = {
    _ALBUM_A_ID: _ALBUM_A_TRACKS,
    _ALBUM_B_ID: _ALBUM_B_TRACKS,
}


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
    operation: str = "resume",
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


def _album_a_native_item() -> dict[str, Any]:
    return {
        "Id": _ALBUM_A_ID,
        "Name": _ALBUM_A_NAME,
        "Type": "MusicAlbum",
        "AlbumArtist": "Artist",
        "Artists": ["Artist"],
        "ProductionYear": 1999,
        "Album": _ALBUM_A_NAME,
    }


class _FakeAlbumStore:
    """In-memory album tracking store that records ``reset_album`` calls."""

    def __init__(self, completed: set[str] | None = None) -> None:
        self._completed: dict[str, set[str]] = {}
        if completed is not None:
            self._completed[_ALBUM_B_ID] = set(completed)
        self.reset_called_with: list[tuple[str, str]] = []

    def completed_ids(self, user_id: str, album_id: str) -> frozenset[str]:
        return frozenset(self._completed.get(album_id, set()))

    async def reset_album(self, user_id: str, album_id: str) -> None:
        self._completed[album_id] = set()
        self.reset_called_with.append((user_id, album_id))


async def _fake_action(
    hass: Any,
    runtime: Any,
    service: str,
    data: Any,
    *,
    context: Any = None,
) -> dict[str, Any]:
    """Fake ``_action``: serve album-B tracks for GET_ALBUM_TRACKS, queue
    ops; fail loudly on any catalog search."""
    if service == SERVICE_GET_ALBUM_TRACKS:
        album_id = data["album_id"]
        # The pending-resume path must call this with the selected album's ID
        # (no catalog search). Serve that album's tracks.
        assert album_id in _ALBUM_TRACKS_BY_ID, (
            f"Unexpected album_id {album_id!r} for GET_ALBUM_TRACKS"
        )
        return {"status": 200, "content": {"Items": list(_ALBUM_TRACKS_BY_ID[album_id])}}
    if service in {"queue_clear", "queue_add", "resolve_media_player"}:
        return {"status": 200, "content": {"success": True, "media_player": _PLAYER}}
    # Any other service (e.g. SERVICE_SEARCH) must NOT be called in the
    # by-ID resume path. Catch it and fail loudly.
    raise AssertionError(f"Unexpected service call: {service!r} data={data!r}")


async def _action_with_resolve(
    hass: Any,
    runtime: Any,
    service: str,
    data: Any,
    *,
    context: Any = None,
) -> dict[str, Any]:
    """Like ``_fake_action`` but also serves ``resolve_media_player``
    (needed for the direct-resume orchestrator test)."""
    if service == SERVICE_RESOLVE_MEDIA_PLAYER:
        return {
            "success": True,
            "media_player": data.get("media_player", _PLAYER),
            "media_player_name": "Test",
            "query": data.get("query"),
            "media_type": "MusicAlbum",
        }
    return await _fake_action(hass, runtime, service, data, context=context)


def _resume_spy(captured: dict[str, Any]) -> Any:
    """Wrap the *real* ``async_resume_album`` to record its ``album_id``
    argument, delegating to the real implementation (so store-filtering,
    first-unplayed, and no-reset behavior are all genuine)."""

    async def spy(
        hass: Any,
        runtime: Any,
        *,
        album_id: str,
        media_player: str,
        context: Any = None,
    ) -> dict[str, Any]:
        captured["album_id"] = album_id
        captured["media_player"] = media_player
        return await async_resume_album(
            hass, runtime, album_id=album_id, media_player=media_player, context=context
        )

    return spy


def _resume_patches(captured: dict[str, Any]) -> list[Any]:
    """All the patches needed to drive a pending resume through the real
    ``async_resume_album`` without touching the search/play tails."""
    return [
        patch(
            "custom_components.jellyfin_assist.orchestration._action",
            new=_fake_action,
        ),
        patch(
            "custom_components.jellyfin_assist.orchestration.async_prepare_play_session",
            new=AsyncMock(return_value={"success": True}),
        ),
        patch(
            "custom_components.jellyfin_assist.orchestration.async_play_item",
            new=AsyncMock(return_value={"success": True}),
        ),
        # The resume dispatch must NOT route through the play/resolve tails.
        patch(
            "custom_components.jellyfin_assist.orchestration._async_execute_playback_plan",
            new=AsyncMock(side_effect=AssertionError("_async_execute_playback_plan must not run for resume")),
        ),
        patch(
            "custom_components.jellyfin_assist.orchestration.async_resolve_media_intent",
            new=AsyncMock(side_effect=AssertionError("async_resolve_media_intent must not run for pending resume")),
        ),
        patch(
            "custom_components.jellyfin_assist.orchestration.async_resume_album",
            new=_resume_spy(captured),
        ),
    ]


def _run_resume(runtime: JellyfinAssistRuntime, hass: FakeHass, selection: int, captured: dict[str, Any]) -> dict[str, Any]:
    with ExitStack() as stack:
        for m in _resume_patches(captured):
            stack.enter_context(m)
        return run(async_play_pending_media(hass, runtime, selection=selection))


# ---------------------------------------------------------------------------
# A — Orchestrator: resume multiple-match stores pending_selection
# ---------------------------------------------------------------------------


class TestResumeMultipleMatchStoresPendingSelection:
    """A resume request with 2 album matches persists all 5 keys in
    ``runtime.pending_selection`` with ``operation="resume"`` and a
    numbered prompt."""

    def test_resume_multiple_match_sets_pending_selection_and_prompt(
        self, tmp_path: Path, monkeypatch: Any
    ) -> None:
        hass = FakeHass(tmp_path, states=[FakeState(_PLAYER, friendly_name="Test")])
        runtime = _make_runtime()

        async def action(*args: Any, **kwargs: Any) -> dict[str, Any]:
            assert args[2] == SERVICE_RESOLVE_MEDIA_PLAYER
            return {
                "success": True,
                "media_player": _PLAYER,
                "media_player_name": "Test",
                "query": "human clay",
                "media_type": "MusicAlbum",
            }

        async def resolver(*args: Any, **kwargs: Any) -> dict[str, Any]:
            assert kwargs.get("reset_album_tracking") is False
            return {
                "success": False,
                "status": "multiple_matches",
                "intent": "MusicAlbum",
                "query": "human clay",
                "media_type": "MusicAlbum",
                "items": [
                    {"id": _ALBUM_A_ID, "name": _ALBUM_A_NAME, "type": "MusicAlbum", "year": 1999},
                    {"id": _ALBUM_B_ID, "name": _ALBUM_B_NAME, "type": "MusicAlbum", "year": 2002},
                ],
                "playback_plan": [],
            }

        monkeypatch.setattr(orchestration, "_action", action)
        monkeypatch.setattr(orchestration, "async_resolve_media_intent", resolver)

        result = run(
            async_media_orchestrator(
                hass,
                runtime,
                query="human clay",
                media_player=_PLAYER,
                media_type="MusicAlbum",
                operation="resume",
            )
        )

        assert result["success"] is False
        assert result["status"] == "multiple_matches"
        # Numbered prompt.
        assert "1. Human Clay (1999)" in result["message"]
        assert "2. Human Clay (Deluxe) (2002)" in result["message"]
        assert "Please select a number." in result["message"]
        # All 5 keys, with operation="resume".
        assert runtime.pending_selection == {
            "items": result["items"],
            "media_player": _PLAYER,
            "operation": "resume",
            "query": "human clay",
            "intent": "MusicAlbum",
        }

    def test_resume_single_match_unchanged_direct_resume(
        self, tmp_path: Path, monkeypatch: Any
    ) -> None:
        """The resume branch's single-match behavior is untouched: a
        successful resolve goes straight to ``async_resume_album`` (no
        pending_selection)."""
        hass = FakeHass(tmp_path, states=[FakeState(_PLAYER, friendly_name="Test")])
        runtime = _make_runtime()

        async def resolver(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "success": True,
                "status": "resolved",
                "intent": "MusicAlbum",
                "query": "human clay",
                "jellyfin_id": _ALBUM_B_ID,
                "playback_plan": [dict(_ALBUM_B_TRACKS[0])],
            }

        captured: dict[str, Any] = {}
        monkeypatch.setattr(orchestration, "_action", _action_with_resolve)
        monkeypatch.setattr(orchestration, "async_resolve_media_intent", resolver)
        monkeypatch.setattr(orchestration, "async_resume_album", _resume_spy(captured))
        monkeypatch.setattr(orchestration, "async_prepare_play_session", AsyncMock(return_value={"success": True}))
        monkeypatch.setattr(orchestration, "async_play_item", AsyncMock(return_value={"success": True}))

        result = run(
            async_media_orchestrator(
                hass,
                runtime,
                query="human clay",
                media_player=_PLAYER,
                media_type="MusicAlbum",
                operation="resume",
            )
        )

        assert result["success"] is True
        assert captured["album_id"] == _ALBUM_B_ID
        # No pending state on the direct-resume path.
        assert runtime.pending_selection is None


# ---------------------------------------------------------------------------
# B — Pending arm: select "1"/"2" dispatches to async_resume_album
# ---------------------------------------------------------------------------


class TestPendingResumeAlbumDispatch:
    """A pending MusicAlbum selection (``operation="resume"``) dispatches
    to ``async_resume_album`` by ``selected_id`` — NOT to
    ``async_resolve_media_intent`` and NOT through the play path."""

    def test_selection_dispatches_to_async_resume_album_by_id(self) -> None:
        runtime = _make_runtime()
        hass = _make_fake_hass()
        _seed_pending_selection(runtime, operation="resume")
        runtime.client.async_get_item = AsyncMock(return_value=_album_b_native_item())

        captured: dict[str, Any] = {}
        result = _run_resume(runtime, hass, selection=2, captured=captured)

        assert result["success"] is True
        # Dispatched to the resume helper by the selected ID.
        assert captured == {"album_id": _ALBUM_B_ID, "media_player": _PLAYER}
        # Pending selection is cleared on success.
        assert runtime.pending_selection is None

    def test_no_search_service_called(self) -> None:
        runtime = _make_runtime()
        hass = _make_fake_hass()
        _seed_pending_selection(runtime, operation="resume")
        runtime.client.async_get_item = AsyncMock(return_value=_album_b_native_item())
        # The client search must never be invoked.
        search_side = AsyncMock(side_effect=AssertionError(
            "catalog search must not be called for by-ID resume"
        ))
        runtime.client.async_get_items = search_side

        captured: dict[str, Any] = {}
        result = _run_resume(runtime, hass, selection=2, captured=captured)

        assert result["success"] is True
        runtime.client.async_get_items.assert_not_called()
        # The fake _action would have raised on any SERVICE_SEARCH dispatch;
        # reaching success proves none was made.
        assert result["jellyfin_id"] == "b-t1"  # no store here -> plan is full

    def test_resume_starts_first_unplayed_track_not_track_one(self) -> None:
        runtime = _make_runtime()
        store = _FakeAlbumStore(completed={"b-t1", "b-t2"})
        runtime.album_tracking_store = store
        hass = _make_fake_hass()
        _seed_pending_selection(runtime, operation="resume")
        runtime.client.async_get_item = AsyncMock(return_value=_album_b_native_item())

        captured: dict[str, Any] = {}
        result = _run_resume(runtime, hass, selection=2, captured=captured)

        assert result["success"] is True
        # First track played is the first UNPLAYED track (N = 3), not track 1.
        assert result["jellyfin_id"] == _FIRST_UNPLAYED_TRACK_ID
        plan_ids = [item["id"] for item in result["playback_plan"]]
        assert plan_ids == ["b-t3", "b-t4", "b-t5"]
        assert "b-t1" not in plan_ids
        assert "b-t2" not in plan_ids

    def test_pending_selection_none_on_success_tracking_not_reset(self) -> None:
        runtime = _make_runtime()
        store = _FakeAlbumStore(completed={"b-t1", "b-t2"})
        runtime.album_tracking_store = store
        hass = _make_fake_hass()
        _seed_pending_selection(runtime, operation="resume")
        runtime.client.async_get_item = AsyncMock(return_value=_album_b_native_item())
        assert store.completed_ids(runtime.user_id, _ALBUM_B_ID) == {"b-t1", "b-t2"}

        captured: dict[str, Any] = {}
        result = _run_resume(runtime, hass, selection=2, captured=captured)

        assert result["success"] is True
        # Pending released on success.
        assert runtime.pending_selection is None
        # The tracking store was NOT reset — resume preserves progress.
        assert store.reset_called_with == []
        assert store.completed_ids(runtime.user_id, _ALBUM_B_ID) == {"b-t1", "b-t2"}

    def test_resume_by_selected_id_propagated(self) -> None:
        """Selecting album A ("1") propagates A's exact pending item ID."""
        runtime = _make_runtime()
        hass = _make_fake_hass()
        _seed_pending_selection(runtime, operation="resume")
        runtime.client.async_get_item = AsyncMock(return_value=_album_a_native_item())

        captured: dict[str, Any] = {}
        with ExitStack() as stack:
            for m in _resume_patches(captured):
                stack.enter_context(m)
            result = run(async_play_pending_media(hass, runtime, selection=1))

        assert result["success"] is True
        # By-ID contract: the pending item's exact id, not a search term.
        assert captured["album_id"] == _ALBUM_A_ID
        assert runtime.pending_selection is None
